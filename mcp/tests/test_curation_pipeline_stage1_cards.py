"""Unit tests for Stage 1 typed CardDecision renderer, large-card batching, and apply boundary."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
from agents_remember.application.curation_pipeline import apply as cp_apply
from agents_remember.application.curation_pipeline import ar_bridge
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.batching import (
    BatchModelClient,
    _index_reply_items,
    chunk_stale_refs,
    max_stale_refs_per_chunk,
    needs_heading_range_batching,
    pack_heading_ranges,
)
from agents_remember.application.curation_pipeline.config import (
    LARGE_CARD_THRESHOLD_BYTES,
    HarnessAbort,
    PipelineARSettings,
    PipelineConfig,
    StopReason,
)
from agents_remember.application.curation_pipeline.draft import HandoffDraft, ProvenanceLedger
from agents_remember.application.curation_pipeline.prompts import (
    build_stage1_cards_prompt,
    build_system_contract,
)
from agents_remember.application.curation_pipeline.stage0 import prep as stage0_prep
from agents_remember.application.curation_pipeline.stage1 import cards as stage1_cards
from agents_remember.application.curation_pipeline.stage1 import renderer as stage1_renderer
from agents_remember.application.curation_pipeline.stage1.cards import (
    Stage1Inputs,
    citation_fix_clean,
    run_stage1,
)
from agents_remember.models.curation_pipeline import LLMCallResult, StructuredCitation
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.worktrees.modules import onboarding_trace as ar_onboarding_trace
from curation_pipeline_test_support import (
    _git_fixture,
    _make_cfg,
    _make_stage0,
    _real_bundle_fixture,
    _ScriptedBackend,
    _StubBridge,
)
from pydantic import ValidationError


def test_large_card_heading_range_batching_without_card_slicing(tmp_path: Path) -> None:
    sections_md = ["# Large Card\n\nIntro paragraph.\n"]
    for idx in range(1, 70):
        sections_md.append(
            f"## Section {idx}\n\nParagraph for anchor `[{idx}]` " + ("detail " * 85) + "\n"
        )
    card_text = "\n".join(sections_md)
    assert len(card_text.encode()) > LARGE_CARD_THRESHOLD_BYTES
    assert stage1_renderer.requires_targeted_edits(card_text)
    assert needs_heading_range_batching(69, 8_192)

    sections = stage1_renderer.index_heading_sections(card_text)
    assert len(sections) == 69
    ranges = pack_heading_ranges(sections, max_output_tokens=8_192)
    assert len(ranges) == 3

    cfg = _make_cfg(tmp_path)
    card_rel = "onboarding/evidence-lifecycle.toml.md"
    card_path = cfg.memory_root / card_rel
    card_path.parent.mkdir(parents=True, exist_ok=True)
    card_path.write_text(card_text, encoding="utf-8")

    # Script one typed SectionEdit per heading range batch; zero card slicing.
    replies: list[dict[str, Any] | LLMCallResult] = [
        {
            "items": [
                {
                    "card": card_rel,
                    "action": "update",
                    "behavior_changed": False,
                    "summary": f"Updated range {i + 1}",
                    "section_edits": [
                        {
                            "heading": f"## Section {i * 24 + 1}",
                            "operation": "append",
                            "body": f"Range {i + 1} updated cleanly.",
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
                "worklistItems": [
                    {
                        "kind": "onboarding_trace",
                        "subject": "onboarding:evidence-lifecycle.toml",
                        "facts": {
                            "cardPath": card_rel,
                            "sourcePath": "evidence-lifecycle.toml",
                        },
                    }
                ],
                "referenceAnchors": {"bySidecar": []},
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
    assert len(backend.requests) == 3
    updated = card_path.read_text(encoding="utf-8")
    assert "Range 1 updated cleanly." in updated
    assert "Range 2 updated cleanly." in updated
    assert "Range 3 updated cleanly." in updated


def _assert_canonical_trace_identity_and_source_blobs() -> None:
    for subject, expected_card in (
        ("onboarding:overview", "onboarding/overview.md"),
        ("onboarding:pkg/sub/overview", "onboarding/pkg/sub/overview.md"),
        ("onboarding:src/a.py", "onboarding/src/a.py.md"),
        ("onboarding:src/a.md", "onboarding/src/a.md.md"),
    ):
        canon = ar_onboarding_trace.card_paths(subject)
        assert canon is not None and canon[0] == expected_card
        assert stage1_renderer.trace_subject_to_card_rel(subject) == expected_card
        assert stage1_renderer.card_to_trace_subject(expected_card) == subject
    assert stage1_renderer.trace_subject_to_card_rel("not-onboarding:x") == ""
    assert stage1_renderer.trace_subject_to_card_rel("onboarding:") == ""
    s0_blobs = _make_stage0(file_diffs={"src/a.py": "+a\n", "src/b.py": "+b\n"})
    blob_diffs = stage1_cards._card_source_diffs(
        "onboarding/overview.md",
        {"facts": {"sourceBlobs": {"src/b.py": "deadbeef"}}},
        None,
        s0_blobs,
    )
    assert blob_diffs == {"src/b.py": "+b\n"}
    # Stage1BatchItem schema requires `id` for constrained decoders; batching falls back to `card`.
    schema = stage1_renderer.Stage1BatchResponse.model_json_schema()
    item_def = schema["$defs"]["Stage1BatchItem"]
    assert "id" in item_def.get("required", ()) and "card" in item_def.get("required", ())
    card_only_reply = {"items": [{"card": "onboarding/src/a.py.md", "action": "unchanged"}]}
    by_id, dups = _index_reply_items(card_only_reply, id_keys=("id", "card"))
    assert list(by_id) == ["onboarding/src/a.py.md"] and not dups
    dup_reply = {
        "items": [
            {"card": "onboarding/src/a.py.md", "action": "unchanged"},
            {
                "id": "onboarding/src/a.py.md",
                "card": "onboarding/src/a.py.md",
                "action": "unchanged",
            },
        ]
    }
    _, dup_ids = _index_reply_items(dup_reply, id_keys=("id", "card"))
    assert dup_ids == {"onboarding/src/a.py.md"}
    ov_reauth = stage1_renderer.CardDecision(
        card="onboarding/pkg/overview.md",
        action="update",
        add_citations=[
            StructuredCitation(finding="f", anchor="n/a", source="pkg/a.py", reference_number=7)
        ],
    )
    assert ov_reauth.add_citations[0].reference_number == 7
    sys_contract = build_system_contract()
    assert "NEW `add_citations` on `overview.md`" in sys_contract
    assert "required_stale_refs" in sys_contract
    s1_ov_prompt = build_stage1_cards_prompt(
        [{"card": "onboarding/pkg/overview.md", "required_stale_refs": [7]}]
    )
    assert "required_stale_refs" in s1_ov_prompt
    ov_plan = stage1_renderer.plan_card_decision(
        "# Ov\n\n## Role\n\n- Old ref. [7]\n", ov_reauth, required_stale_refs={7}
    )
    assert ov_plan.changed and len(ov_plan.add_citations) == 1
    with pytest.raises(ValueError, match=r"R80\.7"):
        stage1_renderer.plan_card_decision("# Ov\n", ov_reauth, required_stale_refs=set())
    assert stage1_cards._CardWork(
        "onboarding/src/a.py.md", "# A\n", {}, [], {}, ("2", "8")
    ).to_item()["required_stale_refs"] == [2, 8]


def test_card_renderer_decisions_r80_7_and_double_md_identity(tmp_path: Path) -> None:
    # Distinct double-.md vs bare identity preserved deterministically.
    assert stage1_renderer.source_to_card_paths("src/a.md") == (
        "onboarding/src/a.md.md",
        "onboarding/src/a.md.json",
    )
    assert stage1_renderer.source_to_card_paths("src/a") == (
        "onboarding/src/a.md",
        "onboarding/src/a.json",
    )
    _assert_canonical_trace_identity_and_source_blobs()

    # SectionEdit forbids GFM citation tables and deleting Governing Overview.
    with pytest.raises(ValidationError, match="GFM citation tables"):
        stage1_renderer.SectionEdit(
            heading="## Evidence",
            operation="replace",
            body="| Finding | Anchor | Source |\n| --- | --- | --- |\n| x | y | z |\n",
        )
    with pytest.raises(ValidationError, match=r"protected heading.*governing_overview"):
        stage1_renderer.SectionEdit(heading="## Governing Overview", operation="delete")

    # overview.md forbids NEW add_citations on route overviews, but permits in-place re-authoring.
    with pytest.raises(ValidationError, match=r"R80\.7"):
        stage1_renderer.CardDecision(
            card="onboarding/pkg/overview.md",
            action="update",
            add_citations=[StructuredCitation(finding="f", anchor="n/a", source="pkg/a.py")],
        )

    # Overview end-citation check & relocation.
    overview = "# Overview\n\n## Section A\n\n- Entry note [1]\n\n## Next Section\n\nProse.\n"
    assert stage1_renderer.check_overview_citations_at_end(overview)
    relocated, moved = stage1_renderer.relocate_overview_r80_7_citations(overview)
    assert moved == 1
    assert not stage1_renderer.check_overview_citations_at_end(relocated)

    with pytest.raises(ValueError):
        stage1_renderer.resolve_confined_card_path(tmp_path, "../../etc/passwd")

    # Card target binding, existence checks, H1/protected-section preservation, and relative overview links.
    card_src = "onboarding/src/a.py.md"
    existing_md = "# A\n\n## Governing Overview\n\nSee [index](overview.md).\n\n## Notes\n\nKeep.\n"
    with pytest.raises(ValidationError, match="level-2"):
        stage1_renderer.SectionEdit(heading="# A", body="Replaced H1")
    with pytest.raises(ValidationError, match="protected heading"):
        stage1_renderer.SectionEdit(heading="## Governing Overview", operation="replace", body="x")
    with pytest.raises(ValidationError, match="embed heading"):
        stage1_renderer.SectionEdit(heading="## Notes", body="ok\n## Sneaky\nbody")
    with pytest.raises(ValidationError, match="citation markers"):
        stage1_renderer.NoteRevisionEdit(ref=1, note="bad [2]")
    with pytest.raises(ValidationError, match="citation markers"):
        stage1_renderer.CardDecision(card=card_src, action="update", summary="added [1]")
    with pytest.raises(ValidationError, match="citation markers"):
        stage1_renderer.CardDecision(
            card=card_src,
            action="update",
            add_citations=[StructuredCitation(finding="bad [1]", anchor="n/a", source="src/a.py")],
        )
    with pytest.raises(ValueError, match="already exists"):
        stage1_renderer.plan_card_decision(
            existing_md, stage1_renderer.CardDecision(card=card_src, action="create")
        )
    with pytest.raises(ValueError, match="does not exist"):
        stage1_renderer.plan_card_decision(
            None, stage1_renderer.CardDecision(card=card_src, action="delete")
        )
    # Wrong-ID single-item delete and wrong card target are refused before planning.
    work_a = stage1_cards._CardWork(card_src, existing_md, {}, [], {})
    _, bad_id_plan, bad_id_err = stage1_cards._parse_and_plan(
        work_a, {"id": "onboarding/b.md", "action": "delete"}, tmp_path
    )
    assert bad_id_plan is None and bad_id_err and "id mismatch" in bad_id_err
    # Nested create links to actual governing overview relative to card (never src/src/overview.md).
    mem_ov = tmp_path / "mem-ov"
    (mem_ov / "onboarding" / "src").mkdir(parents=True)
    (mem_ov / "onboarding" / "src" / "overview.md").write_text("# Src\n", encoding="utf-8")
    plan_nest = stage1_renderer.plan_card_decision(
        None,
        stage1_renderer.CardDecision(card="onboarding/src/sub/b.py.md", action="create"),
        scope=stage1_renderer.CardPlanScope(memory_root=mem_ov),
    )
    assert plan_nest.rendered_markdown is not None
    assert "(../overview.md)" in plan_nest.rendered_markdown
    assert "src/src/" not in plan_nest.rendered_markdown
    plan_same = stage1_renderer.plan_card_decision(
        None,
        stage1_renderer.CardDecision(card=card_src, action="create"),
        scope=stage1_renderer.CardPlanScope(memory_root=mem_ov),
    )
    assert (
        plan_same.rendered_markdown is not None and "(overview.md)" in plan_same.rendered_markdown
    )


def test_stage1_cards_small_batch_and_onboarding_traces(tmp_path: Path) -> None:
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
                    "facts": {"cardPath": card_rel, "sourcePath": "src/a.py"},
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
                        "card": card_rel,
                        "action": "create",
                        "behavior_changed": True,
                        "summary": "Created card",
                        "section_edits": [
                            {"heading": "## Role", "operation": "replace", "body": "Does work."}
                        ],
                    }
                ]
            }
        ]
    )
    bridge = _StubBridge(
        memory_root=cfg.memory_root,
        code_root=cfg.code_root,
        bundle=bundle,
        citation_replies=[{"ok": True}],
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
    assert card_rel in res.created_cards
    assert "## Governing Overview" in (cfg.memory_root / card_rel).read_text(encoding="utf-8")
    assert draft.history[0]["subject"] == "onboarding:src/a.py"
    assert draft.history[0]["disposition"] == "updated"

    # Real producer onboarding_trace facts (markdown/sources/satisfiedBy/route overview) + Pass-2 failure handling.
    real_bundle = {
        "obligations": {
            "worklistItems": [
                {
                    "kind": "onboarding_trace",
                    "subject": "onboarding:overview",
                    "facts": {"markdown": "onboarding/overview.md", "sources": ["src/a.py"]},
                },
                {
                    "kind": "onboarding_trace",
                    "subject": "onboarding:src/done.py",
                    "satisfiedBy": "ROW-DONE01",
                    "facts": {"markdown": "onboarding/src/done.py.md", "sources": ["src/done.py"]},
                },
            ]
        }
    }
    tr_map, _ = stage1_cards.collect_stage1_targets(real_bundle)
    assert "onboarding/overview.md" in tr_map and "onboarding/src/done.py.md" not in tr_map
    cfg2 = _make_cfg(tmp_path / "ov")
    (cfg2.memory_root / "onboarding").mkdir(parents=True, exist_ok=True)
    (cfg2.memory_root / "onboarding/overview.md").write_text(
        "# Root\n\n## Scope\n\nInitial.\n", encoding="utf-8"
    )
    be_ov = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": "onboarding/overview.md",
                        "card": "onboarding/overview.md",
                        "action": "update",
                        "summary": "Updated overview",
                        "section_edits": [
                            {"heading": "## Scope", "operation": "replace", "body": "Updated."}
                        ],
                    }
                ]
            },
            # Pass-2 repair reply after first citation_fix reports stale target.
            {
                "items": [
                    {
                        "id": "onboarding/overview.md",
                        "card": "onboarding/overview.md",
                        "action": "unchanged",
                        "summary": "Checked",
                    }
                ]
            },
        ]
    )
    br_ov = _StubBridge(
        memory_root=cfg2.memory_root,
        code_root=cfg2.code_root,
        bundle=real_bundle,
        citation_replies=[
            {"ok": False, "stale": [{"card": "onboarding/overview.md"}]},
            {"ok": True, "stale": []},
        ],
    )
    cl_ov = BatchModelClient(backend=be_ov, system_prompt="sys")
    dr_ov, pr_ov = HandoffDraft(), ProvenanceLedger()
    run_stage1(
        Stage1Inputs(
            cfg2,
            _make_stage0(bundle=real_bundle, file_diffs={"src/a.py": "+x = 1\n"}),
            cast(InProcessARBridge, br_ov),
            cl_ov,
            dr_ov,
            pr_ov,
        )
    )
    ov_row = next(h for h in dr_ov.history if h["subject"] == "onboarding:overview")
    assert ov_row["disposition"] == "updated"
    assert stage1_cards._pass2_bad_cards(
        {"stale": [{"path": "onboarding/src/a.py.json"}]},
        ["onboarding/src/a.py.md", "onboarding/src/b.py.md"],
    ) == ["onboarding/src/a.py.md"]
    # Persistently unclean Pass-2 citation_fix aborts ANCHOR_RETRY_EXHAUSTED.
    br_fail = _StubBridge(
        memory_root=cfg2.memory_root,
        code_root=cfg2.code_root,
        bundle=real_bundle,
        citation_replies=[{"ok": False, "refused": [{"card": "onboarding/overview.md"}]}] * 4,
    )
    be_fail = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": "onboarding/overview.md",
                        "card": "onboarding/overview.md",
                        "action": "update",
                        "summary": "Edit",
                        "section_edits": [
                            {"heading": "## Scope", "operation": "replace", "body": "Again."}
                        ],
                    }
                ]
            },
            {
                "items": [
                    {
                        "id": "onboarding/overview.md",
                        "card": "onboarding/overview.md",
                        "action": "unchanged",
                    }
                ]
            },
            {
                "items": [
                    {
                        "id": "onboarding/overview.md",
                        "card": "onboarding/overview.md",
                        "action": "unchanged",
                    }
                ]
            },
        ]
    )
    with pytest.raises(HarnessAbort) as ab_p2:
        run_stage1(
            Stage1Inputs(
                cfg2,
                _make_stage0(bundle=real_bundle, file_diffs={"src/a.py": "+x = 1\n"}),
                cast(InProcessARBridge, br_fail),
                BatchModelClient(backend=be_fail, system_prompt="sys"),
                HandoffDraft(),
                ProvenanceLedger(),
            )
        )
    assert ab_p2.value.stop_reason == StopReason.ANCHOR_RETRY_EXHAUSTED

    # Bounded chunking: prefix overflow restores diffs, no-H2 & 15-ref single section chunked,
    # out-of-range heading refused, update+unchanged aggregates truthfully, terminal delete stops.
    _assert_stage1_bounded_chunking_and_delete(tmp_path)


def _assert_stage1_bounded_chunking_and_delete(tmp_path: Path) -> None:
    cfg3 = _make_cfg(tmp_path / "chunk")
    _git_fixture(cfg3.code_root, "init", "-q")
    _git_fixture(cfg3.code_root, "config", "user.name", "Test")
    _git_fixture(cfg3.code_root, "config", "user.email", "test@example.com")
    (cfg3.code_root / "src").mkdir(parents=True, exist_ok=True)
    (cfg3.code_root / "src/big.py").write_text("DIFF_SENTINEL = 1\n", encoding="utf-8")
    _git_fixture(cfg3.code_root, "add", "src/big.py")
    _git_fixture(cfg3.code_root, "commit", "-q", "-m", "init")
    big_card = "onboarding/src/big.py.md"
    (cfg3.memory_root / "knowledge").mkdir(parents=True, exist_ok=True)
    (cfg3.memory_root / "knowledge/layout.json").write_text(
        json.dumps({"schema": "ar-memory-layout/v2", "conversion": "1"}), encoding="utf-8"
    )
    (cfg3.memory_root / "onboarding/src").mkdir(parents=True, exist_ok=True)
    refs_15 = tuple(str(i) for i in range(1, 16))
    (cfg3.memory_root / big_card).write_text(
        "# Big\n\n## Governing Overview\n\nSee [o](overview.md).\n\n## SecA\n\n"
        + " ".join(f"[{i}]" for i in range(1, 16))
        + "\n\n## SecB\n\nOther.\n",
        encoding="utf-8",
    )
    (cfg3.memory_root / "onboarding/src/big.py.json").write_text(
        json.dumps(
            {
                "schema": "ar-onboarding-file/v1",
                "path": "src/big.py",
                "references": {
                    k: {"targets": [{"kind": "invariant", "id": "INV-123456"}], "note": f"n{k}"}
                    for k in refs_15
                },
                "realizes": [],
            }
        ),
        encoding="utf-8",
    )
    be_ch = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": big_card,
                        "card": big_card,
                        "action": "update",
                        "summary": "Chunk 1 updated",
                        "withdraw_refs": list(range(1, 13)),
                    }
                ]
            },
            {
                "items": [
                    {
                        "id": big_card,
                        "card": big_card,
                        "action": "update",
                        "summary": "Chunk 2 updated",
                        "withdraw_refs": list(range(13, 16)),
                    }
                ]
            },
        ],
        budget=4_000,
    )
    cl_ch = BatchModelClient(backend=be_ch, system_prompt="sys", shared_prefix="x " * 5_000)
    br_ch = _StubBridge(memory_root=cfg3.memory_root, code_root=cfg3.code_root)
    s1_ch = Stage1Inputs(
        cfg3,
        _make_stage0(
            file_diffs={"src/big.py": "+DIFF_SENTINEL = 1\n"},
            shared_prefix="x " * 5_000,
        ),
        cast(InProcessARBridge, br_ch),
        cl_ch,
        HandoffDraft(),
        ProvenanceLedger(),
    )
    work_big = stage1_cards._CardWork(
        big_card,
        (cfg3.memory_root / big_card).read_text(encoding="utf-8"),
        {"src/big.py": "+DIFF_SENTINEL = 1\n"},
        [],
        {},
        refs_15,
    )
    stage1_cards._process_large_card(s1_ch, work_big)
    assert len(be_ch.requests) == 2
    assert "+DIFF_SENTINEL = 1" in be_ch.requests[0].user_prompt
    assert s1_ch.result.card_judgments[big_card]["action"] == "update"
    # Multi-chunk update then unchanged aggregates truthfully to action="update".
    stage1_cards._finalize_chunked_judgment(
        s1_ch,
        big_card,
        [
            (
                stage1_renderer.CardDecision(card=big_card, action="update", summary="c1"),
                stage1_renderer.CardApplyPlan(
                    card_rel=big_card,
                    sidecar_rel="onboarding/src/big.py.json",
                    action="update",
                    rendered_markdown=None,
                    changed=True,
                ),
            ),
            (
                stage1_renderer.CardDecision(card=big_card, action="unchanged", summary="c2"),
                stage1_renderer.CardApplyPlan(
                    card_rel=big_card,
                    sidecar_rel="onboarding/src/big.py.json",
                    action="unchanged",
                    rendered_markdown=None,
                    changed=False,
                ),
            ),
        ],
    )
    assert s1_ch.result.card_judgments[big_card]["action"] == "update"
    # Out-of-range heading edit in chunked scope is rejected.
    secs_big = stage1_renderer.index_heading_sections(work_big.existing or "")
    _, bad_rng_plan, bad_rng_err = stage1_cards._parse_and_plan(
        work_big,
        {
            "id": big_card,
            "card": big_card,
            "action": "update",
            "section_edits": [{"heading": "## SecB", "operation": "replace", "body": "Out"}],
        },
        cfg3.code_root,
        chunk_bounds=(frozenset({secs_big[0].heading}), None),
    )
    assert bad_rng_plan is None and bad_rng_err and "outside assigned range" in bad_rng_err
    # Terminal delete on chunk 1 stops immediately without reading deleted card on chunk 2.
    be_del = _ScriptedBackend(
        replies=[
            {"items": [{"id": big_card, "card": big_card, "action": "delete", "summary": "Gone"}]}
        ]
    )
    cl_del = BatchModelClient(backend=be_del, system_prompt="sys")
    s1_del = Stage1Inputs(
        cfg3,
        _make_stage0(),
        cast(InProcessARBridge, br_ch),
        cl_del,
        HandoffDraft(),
        ProvenanceLedger(),
    )
    stage1_cards._process_large_card(s1_del, work_big)
    assert len(be_del.requests) == 1 and big_card in s1_del.result.deleted_cards
    assert not (cfg3.memory_root / big_card).exists()
    # Replacing ## Notes preserves unrequested ### Child; deleting parent with child is refused.
    child_md = (
        "# A\n\n## Governing Overview\n\nSee [o](overview.md).\n\n"
        "## Notes\n\nBefore.\n\n### Child\n\nKeep me.\n"
    )
    child_plan = stage1_renderer.plan_card_decision(
        child_md,
        stage1_renderer.CardDecision(
            card="onboarding/src/a.py.md",
            action="update",
            section_edits=[stage1_renderer.SectionEdit(heading="## Notes", body="New text")],
        ),
    )
    assert "### Child" in (child_plan.rendered_markdown or "") and "Keep me." in (
        child_plan.rendered_markdown or ""
    )
    with pytest.raises(ValueError, match="unrequested child sections"):
        stage1_renderer.plan_card_decision(
            child_md,
            stage1_renderer.CardDecision(
                card="onboarding/src/a.py.md",
                action="update",
                section_edits=[stage1_renderer.SectionEdit(heading="## Notes", operation="delete")],
            ),
        )
    # Out-of-chunk ref mutation is refused by allowed_chunk_refs; short 15-ref card dispatches to chunked path.
    assert needs_heading_range_batching(15, 8_192)
    _, bad_ch_p, bad_ch_e = stage1_cards._parse_and_plan(
        work_big,
        {
            "id": big_card,
            "card": big_card,
            "action": "update",
            "withdraw_refs": [1, 15],
        },
        cfg3.code_root,
        chunk_bounds=(None, frozenset(range(1, 13))),
    )
    assert bad_ch_p is None and bad_ch_e and "outside assigned chunk" in bad_ch_e
    # Duplicate item IDs in one small-batch reply trigger single-item re-ask instead of taking the first.
    be_dup = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": "onboarding/src/d.py.md",
                        "card": "onboarding/src/d.py.md",
                        "action": "delete",
                    },
                    {
                        "id": "onboarding/src/d.py.md",
                        "card": "onboarding/src/d.py.md",
                        "action": "unchanged",
                    },
                ]
            },
            {
                "items": [
                    {
                        "id": "onboarding/src/d.py.md",
                        "card": "onboarding/src/d.py.md",
                        "action": "unchanged",
                    }
                ]
            },
        ]
    )
    (cfg3.memory_root / "onboarding/src/d.py.md").write_text("# D\n", encoding="utf-8")
    cl_dup = BatchModelClient(backend=be_dup, system_prompt="sys")
    s1_dup = Stage1Inputs(
        cfg3,
        _make_stage0(),
        cast(InProcessARBridge, br_ch),
        cl_dup,
        HandoffDraft(),
        ProvenanceLedger(),
    )
    stage1_cards._process_small_cards(
        s1_dup, [stage1_cards._CardWork("onboarding/src/d.py.md", "# D\n", {}, [], {}, ())]
    )
    assert len(be_dup.requests) == 2 and (cfg3.memory_root / "onboarding/src/d.py.md").is_file()


def test_stale_judgment_anchors_author_structured_and_note_revision_byte_identical(
    tmp_path: Path,
) -> None:
    """Reject unchanged on stale anchors; author_structured_references & revise_reference_note work."""
    md = "# doc\n\n## Role\n\n- Uses outside scratch. [3]\n"
    card_rel = "onboarding/docs/layout.md.md"

    # Unchanged allowed with no stale refs, refused when stale ref [3] is required.
    keep_dec = stage1_renderer.CardDecision(card=card_rel, action="unchanged")
    assert not stage1_renderer.plan_card_decision(md, keep_dec).changed
    with pytest.raises(ValueError, match="unresolved stale refs"):
        stage1_renderer.plan_card_decision(md, keep_dec, required_stale_refs={3})

    # Processor-owned [N] markers in section_edits.body are forbidden at schema level.
    with pytest.raises(ValidationError, match="citation markers"):
        stage1_renderer.SectionEdit(heading="## Role", body="- Uses scratch updated. [3]")

    # Section edit that does not address stale [3] is refused.
    edit_only = stage1_renderer.CardDecision(
        card=card_rel,
        action="update",
        section_edits=[
            stage1_renderer.SectionEdit(heading="## Role", body="- Uses scratch updated.")
        ],
    )
    with pytest.raises(ValueError, match="did not address stale references"):
        stage1_renderer.plan_card_decision(md, edit_only, required_stale_refs={3})

    # Re-citing [3] via structured add_citations passes validation.
    recite = stage1_renderer.CardDecision(
        card=card_rel,
        action="update",
        add_citations=[
            StructuredCitation(
                finding="Uses outside scratch.",
                anchor="n/a",
                source="docs/layout.md",
                reference_number=3,
            )
        ],
    )
    plan = stage1_renderer.plan_card_decision(md, recite, required_stale_refs={3})
    assert plan.changed and len(plan.add_citations) == 1

    # ar_bridge lifts authoring.unresolvedTargets & citation_fix_clean rejects stale/unresolved.
    norm = ar_bridge._normalize_citation_fix(
        {"ok": True, "authoring": {"unresolvedTargets": [{"path": "x"}]}, "stale": [{"ref": "3"}]},
        dry_run=False,
    )
    assert norm["unresolvedTargets"] == [{"path": "x"}]
    assert not citation_fix_clean(norm)

    # Real apply_card_plan proof: author_structured_references + note-only revision keeps .md byte-identical.
    code, mem, _code_base, _ = _real_bundle_fixture(tmp_path)
    (code / "docs").mkdir(exist_ok=True)
    (code / "docs" / "layout.md").write_text("# Layout v1\n", encoding="utf-8")
    _git_fixture(code, "add", "docs/layout.md")
    _git_fixture(code, "commit", "-q", "-m", "layout v1")
    old_blob = _git_fixture(code, "rev-parse", "HEAD:docs/layout.md")
    (mem / "onboarding" / "docs").mkdir(parents=True, exist_ok=True)
    card_md = mem / card_rel
    card_md.write_text("# layout\n\n## Role\n\n- Layout summary. [3]\n", encoding="utf-8")
    sidecar = mem / "onboarding" / "docs" / "layout.md.json"
    sidecar.write_text(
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
    recite_plan = stage1_renderer.plan_card_decision(
        card_md.read_text(encoding="utf-8"), recite, required_stale_refs={3}, code_root=code
    )
    applied = cp_apply.apply_card_plan(mem, code, recite_plan, author="261112-BUG-L109")
    assert applied.ok, applied.error

    # Note-only CardDecision routes via revise_reference_note and leaves .md byte-identical.
    md_bytes_before = card_md.read_bytes()
    note_dec = stage1_renderer.CardDecision(
        card=card_rel,
        action="update",
        revise_notes=[
            stage1_renderer.NoteRevisionEdit(ref=3, note="Updated note via revise_reference_note.")
        ],
    )
    note_plan = stage1_renderer.plan_card_decision(
        card_md.read_text(encoding="utf-8"), note_dec, required_stale_refs={3}, code_root=code
    )
    assert note_plan.rendered_markdown is None
    note_res = cp_apply.apply_card_plan(mem, code, note_plan, author="261112-BUG-L109")
    assert note_res.ok and not note_res.changed_md and note_res.changed_sidecar, note_res.error
    assert card_md.read_bytes() == md_bytes_before
    sc_doc = json.loads(sidecar.read_text(encoding="utf-8"))
    assert sc_doc["references"]["3"]["note"] == "Updated note via revise_reference_note."


def test_truncated_judgment_anchors_and_chunked_large_card(tmp_path: Path) -> None:
    """Verify judgmentAnchorsTruncated completeness and <=24-ref chunked execution."""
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
    (mem_root / "knowledge").mkdir(parents=True)
    (mem_root / "knowledge" / "layout.json").write_text(
        canonical_text({"schema": "ar-memory-layout/v2", "conversion": "1"}), encoding="utf-8"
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
        canonical_text(
            {
                "schema": "ar-onboarding-file/v1",
                "path": "mcp/tests/evidence-lifecycle.toml",
                "realizes": [],
                "references": {
                    str(n): {"note": f"Note {n}", "targets": [{"kind": "unresolved", "text": "t"}]}
                    for n in range(1, 64)
                },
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

    seen_labels: list[str] = []

    class _ChunkBackend:
        profile_name = "stub"
        default_max_tokens = 16_384
        max_items_per_batch = 4

        def prompt_budget(self) -> int:
            return 200_000

        def complete_json(self, request: Any) -> Any:
            seen_labels.append(request.slice_key.split(":", 1)[1])
            cards_payload = json.loads(request.user_prompt.split("--- CARDS ---\n", 1)[1].strip())
            chunk_nums = sorted(int(k) for k in cards_payload[0]["sidecar_references"])
            assert 1 <= len(chunk_nums) <= 24
            assert "# Evidence Lifecycle" in cards_payload[0]["existing_markdown"]
            reply = {
                "items": [
                    {
                        "card": card_rel,
                        "action": "update",
                        "behavior_changed": False,
                        "summary": f"Chunk {len(chunk_nums)}",
                        "revise_notes": [
                            {"ref": n, "note": f"Revised note {n}"} for n in chunk_nums
                        ],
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
    )
    bridge = _StubBridge(
        memory_root=mem_root,
        code_root=code_root,
        bundle=bundle,
        untruncated_anchors_by_sidecar={
            "onboarding/mcp/tests/evidence-lifecycle.toml.json": full_anchors
        },
    )
    client = BatchModelClient(backend=cast(Any, _ChunkBackend()), system_prompt="sys")
    prov = ProvenanceLedger()
    stage1_cards.run_stage1(
        Stage1Inputs(cfg, stage0, cast(Any, bridge), client, HandoffDraft(), prov)
    )
    assert len(seen_labels) == 3
    assert any(
        a["kind"] == "untruncated_judgment_anchors_fetched" for a in prov.deterministic_alignments
    )
    sc_final = json.loads(sidecar_path.read_text(encoding="utf-8"))
    for n in range(1, 64):
        assert sc_final["references"][str(n)]["note"] == f"Revised note {n}"

    # Fail closed if judgmentAnchorsTruncated > 0 with neither census nor judgmentRefs.
    bad_ctx = Stage1Inputs(
        cfg,
        stage0,
        cast(Any, _StubBridge(memory_root=mem_root, code_root=code_root)),
        client,
        HandoffDraft(),
        ProvenanceLedger(),
    )
    with pytest.raises(HarnessAbort) as exc_info:
        stage1_cards._resolve_anchors(
            bad_ctx,
            card_rel,
            {
                "document": "mcp/tests/evidence-lifecycle.toml.md",
                "judgmentAnchors": truncated_anchors,
                "judgmentAnchorsTruncated": 43,
            },
        )
    assert exc_info.value.stop_reason == StopReason.SCHEMA_OR_REGISTRY_DRIFT


def test_normalize_citation_fix_duplicate_ref_and_census_lookup(tmp_path: Path) -> None:
    """Verify authoring.refused merge, duplicate reference_number rejection, and census projection."""
    norm = ar_bridge._normalize_citation_fix(
        {
            "ok": False,
            "rewrittenSidecars": [f"onboarding/clean_{i}.json" for i in range(4)],
            "authoring": {
                "authoredCards": [f"onboarding/clean_{i}.md" for i in range(4)],
                "refused": [
                    {
                        "card": "onboarding/mcp/tests/test_review_final_output_receipt.py.md",
                        "reason": "lines 75 and 76 both re-author reference [24]",
                    }
                ],
                "unresolvedTargets": [],
            },
            "stale": [],
        },
        dry_run=False,
    )
    assert len(norm["refused"]) == 1
    assert "test_review_final_output_receipt.py.md" in norm["refused"][0]["card"]

    # CardDecision rejects duplicate reference_number and withdraw/revise overlap.
    with pytest.raises(ValidationError, match="duplicate reference numbers"):
        stage1_renderer.CardDecision(
            card="onboarding/x.md",
            action="update",
            add_citations=[
                StructuredCitation(finding="one", anchor="a", source="a.py", reference_number=24),
                StructuredCitation(finding="two", anchor="b", source="b.py", reference_number=24),
            ],
        )
    with pytest.raises(ValidationError, match="cannot overlap"):
        stage1_renderer.CardDecision(
            card="onboarding/x.md",
            action="update",
            revise_notes=[stage1_renderer.NoteRevisionEdit(ref=24, note="n")],
            withdraw_refs=[24],
        )

    with pytest.raises(ValidationError, match="reference_number=null"):
        stage1_renderer.CardDecision(
            card="onboarding/x.md",
            action="create",
            add_citations=[
                StructuredCitation(finding="one", anchor="a", source="a.py", reference_number=1),
            ],
        )

    p = build_stage1_cards_prompt([{"card": "onboarding/x.md", "judgment_anchors": []}])
    assert "Forbid GFM citation tables" in p
    assert "reference_number: null" in p

    # Direct coverage of InProcessARBridge.untruncated_judgment_anchors projection.
    cfg = _make_cfg(tmp_path)
    br = InProcessARBridge.__new__(InProcessARBridge)
    br.cfg = cfg
    br.stats = ar_bridge.BridgeStats()
    br._reference_census = {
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
        ]
    }
    projected = br.untruncated_judgment_anchors("/onboarding/a.json")
    assert len(projected) == 1 and projected[0]["field"] == "references.1.targets.0"
