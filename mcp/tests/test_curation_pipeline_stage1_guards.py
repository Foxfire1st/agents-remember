"""Unit tests for Stage 1 citation source guards, withdrawn refs, traces, and diff fallbacks."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from agents_remember.application.curation_pipeline import apply as cp_apply
from agents_remember.application.curation_pipeline.batching import CallRecord
from agents_remember.application.curation_pipeline.draft import HandoffDraft, ProvenanceLedger
from agents_remember.application.curation_pipeline.prompts import (
    StagePromptContext,
    build_stage1_cards_prompt,
    build_stage2a_knowledge_prompt,
    build_system_contract,
    sanitize_prompt_text,
)
from agents_remember.application.curation_pipeline.stage1 import cards as stage1_cards
from agents_remember.application.curation_pipeline.stage1 import renderer as stage1_renderer
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Inputs, Stage1Result
from agents_remember.models.curation_pipeline import StructuredCitation
from agents_remember.models.knowledge_files import canonical_text
from curation_pipeline_test_support import _make_cfg, _make_stage0
from pydantic import ValidationError


def test_citation_source_guard_and_unresolved_rollback(tmp_path: Path) -> None:
    """Scheme-prefix/path guards at validation & rollback on new unresolved targets in apply_card_plan."""
    code_root = tmp_path / "code"
    mem_root = tmp_path / "mem"
    (code_root / "mcp" / "tests").mkdir(parents=True)
    (code_root / "mcp" / "tests" / "test_knowledge_curation_bundle.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    (code_root / "mcp" / "tests" / "test_other.py").write_text(
        "def test_b():\n    assert True\n", encoding="utf-8"
    )

    p = build_stage1_cards_prompt([{"card": "onboarding/overview.md"}])
    assert "scheme prefixes (`code:`/`memory:`/`task:`/`file:`)" in p

    orig = "# Card\n\n## Evidence\n\n- Old note. [1]\n"
    card_rel = "onboarding/mcp/tests/test_knowledge_curation_bundle.py.md"

    # Scheme prefix rejected at CardDecision validation.
    with pytest.raises(ValidationError, match="scheme prefixes"):
        stage1_renderer.CardDecision(
            card=card_rel,
            action="update",
            add_citations=[
                StructuredCitation(
                    finding="Bundle note.",
                    anchor="n/a",
                    source="code:mcp/tests/test_knowledge_curation_bundle.py",
                    reference_number=1,
                )
            ],
        )

    # Nonexistent file rejected when code_root supplied.
    missing_dec = stage1_renderer.CardDecision(
        card=card_rel,
        action="update",
        add_citations=[
            StructuredCitation(
                finding="Missing note.",
                anchor="n/a",
                source="mcp/tests/does_not_exist.py",
                reference_number=1,
            )
        ],
    )
    with pytest.raises(ValueError, match="citation source path missing"):
        stage1_renderer.plan_card_decision(orig, missing_dec, code_root=code_root)

    # Semicolon-separated backtick-stripped bare paths pass with code_root.
    good_dec = stage1_renderer.CardDecision(
        card=card_rel,
        action="update",
        add_citations=[
            StructuredCitation(
                finding="Good note.",
                anchor="n/a",
                source="`mcp/tests/test_knowledge_curation_bundle.py`; mcp/tests/test_other.py:1-2",
                reference_number=1,
            )
        ],
    )
    assert stage1_renderer.plan_card_decision(orig, good_dec, code_root=code_root).changed

    # sidecar_unresolved_targets + apply_card_plan rollback on new unresolved targets.
    card_path = mem_root / card_rel
    card_path.parent.mkdir(parents=True)
    card_path.write_text("# Card\n\n## Evidence\n\n- Kept. [1]\n", encoding="utf-8")
    sidecar_path = card_path.with_suffix(".json")
    carried = canonical_text(
        {
            "schema": "ar-onboarding-file/v1",
            "path": "mcp/tests/test_knowledge_curation_bundle.py",
            "realizes": [],
            "references": {"1": {"targets": [{"kind": "unresolved", "text": "carried-debt"}]}},
        }
    )
    sidecar_path.write_text(carried, encoding="utf-8")
    pre_u = cp_apply.sidecar_unresolved_targets(mem_root, card_rel)
    assert len(pre_u) == 1 and next(iter(pre_u))[0] == "1"

    # Inject a new unresolved target via monkeypatched author_structured_references -> rolls back!
    snap_md, snap_sc = card_path.read_bytes(), sidecar_path.read_bytes()
    orig_author = cp_apply._ca.author_structured_references

    def _inject_unresolved(
        memory_root: Path, code_root: Path, card: str, citations: Any, *, dry_run: bool = False
    ) -> Any:
        del memory_root, code_root, card, citations, dry_run
        doc = json.loads(sidecar_path.read_text(encoding="utf-8"))
        doc["references"]["545"] = {"targets": [{"kind": "unresolved", "text": "bad-target"}]}
        sidecar_path.write_text(canonical_text(doc), encoding="utf-8")
        return cp_apply.WriteManifest(written=(card_rel, card_rel.replace(".md", ".json")))

    plan = stage1_renderer.plan_card_decision(orig, good_dec, code_root=code_root)
    cp_apply._ca.author_structured_references = _inject_unresolved
    try:
        res = cp_apply.apply_card_plan(mem_root, code_root, plan, author="L109")
    finally:
        cp_apply._ca.author_structured_references = orig_author
    assert not res.ok and res.new_unresolved
    assert card_path.read_bytes() == snap_md and sidecar_path.read_bytes() == snap_sc


def test_withdrawn_refs_strict_int_and_dropped_marker_guard() -> None:
    """StrictInt withdraw_refs, dropped-marker refusal, valid withdrawal, and contract text."""
    orig = "# test_record_integrity\n\n## Lanes\n\n- The lane this module is registered in. [17]\n"
    card_rel = "onboarding/mcp/tests/test_record_integrity.py.md"

    # Dropping [17] without listing it in withdraw_refs is refused.
    dropped = stage1_renderer.CardDecision(
        card=card_rel,
        action="update",
        section_edits=[
            stage1_renderer.SectionEdit(
                heading="## Lanes", body="- The lane registration is tracked."
            )
        ],
    )
    with pytest.raises(ValueError, match="dropped markers \\['17'\\] not in withdraw_refs"):
        stage1_renderer.plan_card_decision(orig, dropped)

    # Bracketed or string withdraw_refs are rejected by StrictInt validation.
    for bad_raw in (["[17]"], ["17"]):
        with pytest.raises(ValidationError):
            stage1_renderer.CardDecision.model_validate(
                {"card": card_rel, "action": "update", "withdraw_refs": bad_raw}
            )

    # Integer withdraw_refs=[17] cleanly strips [17] and satisfies required_stale_refs={17}.
    withdraw_dec = stage1_renderer.CardDecision(
        card=card_rel,
        action="update",
        withdraw_refs=[17],
    )
    plan = stage1_renderer.plan_card_decision(orig, withdraw_dec, required_stale_refs={17})
    assert plan.changed and plan.rendered_markdown is not None
    assert "[17]" not in plan.rendered_markdown

    contract_text = build_system_contract()
    assert "CardDecision" in contract_text and "forbid GFM citation tables" in contract_text


def test_onboarding_trace_uses_counted_change(tmp_path: Path) -> None:
    """_emit_onboarding_traces checks post_stage1_bundle countedChange then AR counted_change."""
    cfg = _make_cfg(tmp_path)
    card_rel = "onboarding/mcp/tests/test-evidence-lanes.toml.md"
    md_path = cfg.memory_root / card_rel
    sc_path = md_path.with_suffix(".json")
    md_path.parent.mkdir(parents=True, exist_ok=True)
    orig_md = b"# Lane catalog\n\n- Registered lanes [1].\n"
    orig_sc = json.dumps(
        {
            "references": {
                "1": {
                    "targets": [
                        {
                            "kind": "test",
                            "anchor": {
                                "blob": "aaaa",
                                "content": "sha256:1111",
                                "locator": {"kind": "line_range", "start": 706, "end": 706},
                            },
                        }
                    ]
                }
            }
        }
    ).encode("utf-8")
    shifted_sc = json.dumps(
        {
            "references": {
                "1": {
                    "targets": [
                        {
                            "kind": "test",
                            "anchor": {
                                "blob": "bbbb",
                                "content": "sha256:1111",
                                "locator": {"kind": "line_range", "start": 708, "end": 708},
                            },
                        }
                    ]
                }
            }
        }
    ).encode("utf-8")
    md_path.write_bytes(orig_md)
    sc_path.write_bytes(shifted_sc)

    work_item = {
        "kind": "onboarding_trace",
        "subject": "onboarding:mcp/tests/test-evidence-lanes.toml",
        "facts": {"cardPath": card_rel, "countedChange": False},
    }
    call = CallRecord(
        call_id="call-0001",
        phase="stage1_cards",
        slice_label="card",
        prompt_sha256="sha1",
        parsed_json={},
    )
    judg = {card_rel: {"action": "update", "summary": "updated"}}

    # Case 1: post_stage1_bundle explicitly reports countedChange=False -> no_impact + alignment log.
    draft1, prov1 = HandoffDraft(), ProvenanceLedger()
    res1 = Stage1Result(
        card_judgments=dict(judg),
        edited_cards=[card_rel],
        post_stage1_bundle={"obligations": {"worklistItems": [work_item]}},
    )
    ctx1 = Stage1Inputs(
        cfg,
        _make_stage0(bundle={"obligations": {"worklistItems": [work_item]}}),
        cast(Any, object()),
        cast(Any, object()),
        draft1,
        prov1,
        res1,
        {card_rel: call},
    )
    stage1_cards._emit_onboarding_traces(
        ctx1, {card_rel: (orig_md, orig_sc)}, {card_rel: work_item}
    )
    assert draft1.history[0]["disposition"] == "no_impact"
    assert any(
        a["kind"] == "uncounted_card_edit_to_no_impact"
        and a["subject"] == "onboarding:mcp/tests/test-evidence-lanes.toml"
        for a in prov1.deterministic_alignments
    )

    # Case 2: bundle omits countedChange -> fallback to AR counted_change downgrades mechanical shift.
    no_flag_item = {
        "kind": "onboarding_trace",
        "subject": "onboarding:mcp/tests/test-evidence-lanes.toml",
        "facts": {"cardPath": card_rel},
    }
    draft2, prov2 = HandoffDraft(), ProvenanceLedger()
    res2 = Stage1Result(
        card_judgments=dict(judg),
        edited_cards=[card_rel],
        post_stage1_bundle={"obligations": {"worklistItems": [no_flag_item]}},
    )
    ctx2 = Stage1Inputs(
        cfg,
        _make_stage0(bundle={"obligations": {"worklistItems": [no_flag_item]}}),
        cast(Any, object()),
        cast(Any, object()),
        draft2,
        prov2,
        res2,
        {card_rel: call},
    )
    stage1_cards._emit_onboarding_traces(
        ctx2, {card_rel: (orig_md, orig_sc)}, {card_rel: no_flag_item}
    )
    assert draft2.history[0]["disposition"] == "no_impact"

    # Case 3: real Markdown edit stays 'updated'.
    md_path.write_bytes(orig_md + b"- Added new prewarm module.\n")
    draft3, prov3 = HandoffDraft(), ProvenanceLedger()
    res3 = Stage1Result(
        card_judgments=dict(judg),
        edited_cards=[card_rel],
        post_stage1_bundle={"obligations": {"worklistItems": [no_flag_item]}},
    )
    ctx3 = Stage1Inputs(
        cfg,
        _make_stage0(bundle={"obligations": {"worklistItems": [no_flag_item]}}),
        cast(Any, object()),
        cast(Any, object()),
        draft3,
        prov3,
        res3,
        {card_rel: call},
    )
    stage1_cards._emit_onboarding_traces(
        ctx3, {card_rel: (orig_md, orig_sc)}, {card_rel: no_flag_item}
    )
    assert draft3.history[0]["disposition"] == "updated"
    assert not prov3.deterministic_alignments


def test_uncovered_unexplained_hunks_1_item_per_file_and_oversized_diff_fallback(
    tmp_path: Path,
) -> None:
    """uncovered hunks collapse to 1 item/file (2 not 297), emit traces, summarize huge diffs."""
    hunks = [
        {
            "path": "dashboard/package-lock.json",
            "coverageState": "uncovered",
            "admits": ["onboarding_trace"],
            "satisfiedBy": None,
            "worklistItemId": f"sha256:{i:064x}",
        }
        for i in range(295)
    ] + [
        {
            "path": "dashboard/panda.config.ts",
            "coverageState": "uncovered",
            "admits": ["onboarding_trace"],
            "satisfiedBy": None,
            "worklistItemId": f"sha256:{(1000 + i):064x}",
        }
        for i in range(2)
    ]
    bundle = {
        "obligations": {
            "worklistItems": [
                {
                    "kind": "unexplained_hunk",
                    "subject": "hunk:dashboard/panda.config.ts@a..b",
                    "facts": {
                        "onboardingTrace": {"subject": "onboarding:dashboard/panda.config.ts"}
                    },
                }
            ],
            "referenceAnchors": {"bySidecar": []},
        },
        "unexplainedHunks": hunks,
    }
    trace_by_card, ref_by_card = stage1_cards.collect_stage1_targets(bundle)
    assert ref_by_card == {}
    assert len(trace_by_card) == 2
    assert set(trace_by_card) == {
        "onboarding/dashboard/package-lock.json.md",
        "onboarding/dashboard/panda.config.ts.md",
    }

    cfg = _make_cfg(tmp_path)
    huge_diff = "\n".join(
        f'@@ -{i * 10},3 +{i * 10},4 @@\n-  "pkg-{i}": "1.0.0",\n+  "pkg-{i}": "1.0.1",'
        for i in range(1, 2000)
    )
    prov = ProvenanceLedger()
    stage0 = _make_stage0(bundle=bundle, file_diffs={"dashboard/package-lock.json": huge_diff})
    client = SimpleNamespace(prompt_budget=4000)
    ctx = Stage1Inputs(
        cfg,
        stage0,
        cast(Any, object()),
        cast(Any, client),
        HandoffDraft(),
        prov,
        Stage1Result(post_stage1_bundle=bundle),
        {
            "onboarding/dashboard/package-lock.json.md": CallRecord(
                "call-0001", "stage1_cards", "pkg", "sha1", {}
            ),
            "onboarding/dashboard/panda.config.ts.md": CallRecord(
                "call-0001", "stage1_cards", "panda", "sha1", {}
            ),
        },
    )
    work = stage1_cards._CardWork(
        "onboarding/dashboard/package-lock.json.md",
        "# package-lock.json\n",
        {"dashboard/package-lock.json": huge_diff},
        [],
        {},
        (),
    )
    fitted = stage1_cards._fit_card_diffs(ctx, work)
    assert (
        "[oversized diff summarized for dashboard/package-lock.json:"
        in fitted.source_diffs["dashboard/package-lock.json"]
    )
    assert any(
        a["kind"] == "oversized_card_diff_summarized" and a["path"] == "dashboard/package-lock.json"
        for a in prov.deterministic_alignments
    )

    stage1_cards._emit_onboarding_traces(ctx, {}, trace_by_card)
    emitted_subjects = {h["subject"] for h in ctx.draft.history}
    assert emitted_subjects == {
        "onboarding:dashboard/package-lock.json",
        "onboarding:dashboard/panda.config.ts",
    }


def test_verbatim_preservation_and_hunk_sha256() -> None:
    """sanitize_prompt_value preserves verbatim Git/memory content and hunk:sha256 IDs."""
    card_prompt = build_stage1_cards_prompt(
        [
            {
                "card": "onboarding/docs/reference/runtime-layout.md.md",
                "existing_markdown": "Uses `/var/tmp/agents-remember/` outside scratch.\n",
                "source_diffs": {"a.py": "+path = '/var/tmp/agents-remember/x'\n"},
                "judgment_anchors": [],
            }
        ],
        strip_roots=("/var/tmp/agents-remember/ar-954f1983a1eb",),
    )
    assert "`/var/tmp/agents-remember/`" in card_prompt
    assert "'/var/tmp/agents-remember/x'" in card_prompt

    hunk_id = "hunk:sha256:" + ("a" * 64)
    pctx = StagePromptContext(leaf_id="L3", task_doc_ref="t/leaf.json")
    unexp_prompt = build_stage2a_knowledge_prompt(
        "unexplained", [{"id": hunk_id, "subject": hunk_id}], pctx
    )
    assert unexp_prompt.count(hunk_id) >= 2
    assert "hunk:<sha256>" not in unexp_prompt
    assert sanitize_prompt_text(f"row {hunk_id} failed") == f"row {hunk_id} failed"
