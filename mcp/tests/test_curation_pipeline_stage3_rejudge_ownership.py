"""Unit tests for Stage 3 rejudgment/patch ownership context, scoped draft diffs, diagnostics, and checkpoint restore."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.config import HarnessAbort, StopReason
from agents_remember.application.curation_pipeline.draft import HandoffDraft, ProvenanceLedger
from agents_remember.application.curation_pipeline.post_mqc_checkpoint import (
    CheckpointBuildInputs,
    build_post_mqc_checkpoint,
    load_post_mqc_checkpoint,
    restore_stage_objects,
    write_post_mqc_checkpoint,
)
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.curation_pipeline.stage3 import mqc as stage3_mqc
from agents_remember.application.curation_pipeline.stage3 import publish as stage3_publish
from agents_remember.application.curation_pipeline.stage3 import rejudge as stage3_rejudge
from agents_remember.application.curation_pipeline.stage3 import (
    rejudge_context as stage3_rejudge_context,
)
from agents_remember.application.curation_pipeline.stage3.publish import Stage3Inputs
from agents_remember.models.knowledge_files import canonical_text
from curation_pipeline_test_support import (
    _make_cfg,
    _make_stage0,
    _ScriptedBackend,
    _StubBridge,
)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canonical_text(payload), encoding="utf-8")


def _setup_inv_002a1g_fixture(
    tmp_path: Path,
) -> tuple[Any, str, Any, Stage1Result, Stage2Result, HandoffDraft]:
    cfg = _make_cfg(tmp_path)
    inv_id = "INV-002A1G"
    _write_json(
        cfg.memory_root / "knowledge" / "invariants" / f"{inv_id}-catalog.json",
        {
            "schema": "ar-invariant/v1",
            "id": inv_id,
            "title": "Catalog feature control",
            "statement": "Catalog feature controls must remain synchronized with role launch state.",
            "revision": 1,
            "origin": {"task": "260715-CFGUI"},
        },
    )
    for rel, realizes in (
        ("src/RoleLaunchFeatures.tsx", [{"id": "RLZ-000KJN", "invariant": inv_id}]),
        (
            "src/OtherA.tsx",
            [
                {"id": "RLZ-1A9CAN", "invariant": inv_id},
                {"id": "RLZ-FOREIGN", "invariant": "INV-OTHER1"},
            ],
        ),
        ("src/OtherB.tsx", [{"id": "RLZ-Q50PP6", "invariant": inv_id}]),
    ):
        _write_json(
            cfg.memory_root / "onboarding" / f"{rel}.json",
            {"schema": "ar-sidecar/v1", "path": rel, "realizes": realizes, "proves": []},
        )
    post_s1_bundle = {
        "linkedItems": [
            {
                "invariantId": inv_id,
                "worklistItemKind": "touched_invariant",
                "anchors": [
                    {
                        "id": "RLZ-000KJN",
                        "path": "src/RoleLaunchFeatures.tsx",
                        "class": "moved_or_absent",
                    },
                    {"id": "RLZ-1A9CAN", "path": "src/OtherA.tsx", "class": "untouched"},
                    {"id": "RLZ-Q50PP6", "path": "src/OtherB.tsx", "class": "untouched"},
                ],
                "hunks": [{"path": "src/RoleLaunchFeatures.tsx"}],
            },
            {
                "invariantId": "INV-OTHER1",
                "worklistItemKind": "touched_invariant",
                "anchors": [
                    {"id": "RLZ-FOREIGN", "path": "src/OtherA.tsx", "class": "moved_or_absent"}
                ],
                "hunks": [],
            },
        ],
        "obligations": {"worklistItems": []},
    }
    stale_s0_bundle = {
        "linkedItems": [
            {
                "invariantId": inv_id,
                "worklistItemKind": "touched_invariant",
                "anchors": [
                    {
                        "id": "RLZ-000KJN",
                        "path": "src/RoleLaunchFeatures.tsx",
                        "class": "moved_or_absent",
                    }
                ],
                "hunks": [],
            }
        ],
        "obligations": {"worklistItems": []},
    }
    diffs_map = {
        "src/RoleLaunchFeatures.tsx": "-old launch control\n+delegates to CatalogFeatureControl",
        "src/grammar/CatalogFeatureControl.tsx": "+export function CatalogFeatureControl() { return syncRoleLaunch(); }",
        "tests/catalog.test.ts": "+test('CatalogFeatureControl syncs role launch', () => {});",
        "src/unrelated.ts": "+const unrelated = 1;",
    }
    s0 = replace(
        _make_stage0(bundle=stale_s0_bundle, file_diffs=diffs_map),
        leaf_id="260715-CFGUI-L2",
    )
    s1 = Stage1Result(post_stage1_bundle=post_s1_bundle)
    s2 = Stage2Result(
        linked_paths_by_inv={
            inv_id: ["src/RoleLaunchFeatures.tsx", "src/OtherA.tsx", "src/OtherB.tsx"]
        },
        owned_entry_ids_by_inv={inv_id: ["RLZ-000KJN", "RLZ-1A9CAN", "RLZ-Q50PP6"]},
        required_cover_ids_by_inv={inv_id: ["RLZ-000KJN"]},
        invariant_outcomes={inv_id: {"disposition": "extended"}},
    )
    draft = HandoffDraft(
        entries=[
            {
                "id": "s2-0001",
                "invariant_id": inv_id,
                "keep": ["statement"],
                "target": [
                    {
                        "path": "src/grammar/CatalogFeatureControl.tsx",
                        "locator": {"kind": "file"},
                        "rationale": "New control realization.",
                    }
                ],
                "proofs": [{"test": "tests/catalog.test.ts::syncs", "facet": "sync"}],
            },
            {"id": "s2-noside", "invariant_id": inv_id, "keep": ["statement"]},
        ],
        history=[
            {
                "subject": inv_id,
                "disposition": "extended",
                "reason": "Prior mutated row.",
                "covers": ["RLZ-1A9CAN", {"id": "RLZ-FOREIGN"}, {"handoff": "s2-0001"}],
            }
        ],
    )
    return cfg, inv_id, s0, s1, s2, draft


def _assert_inv_002a1g_diagnostics_and_duplicates(ctx: Stage3Inputs, inv_id: str, cev: Any) -> None:
    str_probs = stage2_dtos.validate_covers_ownership(
        ["RLZ-000KJN", "RLZ-FOREIGN"],
        subject=inv_id,
        owned_entry_ids=cev.owned_entry_ids,
        owned_handoff_handles=cev.existing_handoff_handles,
        disposition="extended",
    )
    assert len(str_probs) == 1 and str_probs[0].code == "foreign_cover_id"
    assert "'RLZ-FOREIGN'" in str_probs[0].message
    assert "['RLZ-000KJN', 'RLZ-1A9CAN', 'RLZ-Q50PP6']" in str_probs[0].message
    ho_probs = stage2_dtos.validate_covers_ownership(
        [{"handoff": "RLZ-000KJN"}],
        subject=inv_id,
        owned_entry_ids=cev.owned_entry_ids,
        owned_handoff_handles=cev.existing_handoff_handles,
        disposition="extended",
    )
    assert len(ho_probs) == 1 and ho_probs[0].code == "unknown_handoff_cover"
    assert "'RLZ-000KJN'" in ho_probs[0].message
    assert "existing_handoff_handles=['s2-0001']" in ho_probs[0].message

    dup_items = [
        {
            "id": inv_id,
            "disposition": "no_impact",
            "history_row": {"subject": inv_id, "disposition": "no_impact", "reason": n},
        }
        for n in ("1", "2")
    ]
    ctx_dup = Stage3Inputs(
        cfg=ctx.cfg,
        stage0=ctx.stage0,
        stage1=ctx.stage1,
        stage2=ctx.stage2,
        bridge=ctx.bridge,
        client=BatchModelClient(
            backend=_ScriptedBackend(replies=[{"items": dup_items}, {"items": dup_items}]),
            system_prompt="sys",
        ),
        draft=HandoffDraft(),
        provenance=ProvenanceLedger(),
    )
    with pytest.raises(HarnessAbort) as dup_exc:
        stage3_rejudge._rejudge_one_invariant(ctx_dup, inv_id, ("MF-DUP", "dup"), 2)
    assert dup_exc.value.stop_reason is StopReason.LLM_SCHEMA_INVALID
    assert "duplicate_item_id" in str(dup_exc.value)


def _assert_inv_002a1g_siblings_and_checkpoint(
    tmp_path: Path, ctx: Stage3Inputs, inv_id: str
) -> None:
    owned_stage3 = stage3_rejudge_context.collect_stage3_owned_map(ctx)
    assert owned_stage3[inv_id] == frozenset({"RLZ-000KJN", "RLZ-1A9CAN", "RLZ-Q50PP6"})
    good_q50_patch = {
        "upsert_history": [
            {
                "subject": inv_id,
                "disposition": "moved",
                "reason": "Re-anchored RLZ-Q50PP6.",
                "covers": [{"id": "RLZ-Q50PP6"}],
            }
        ]
    }
    bad_foreign_patch = {
        "upsert_history": [
            {
                "subject": inv_id,
                "disposition": "moved",
                "reason": "Wrong ID.",
                "covers": [{"id": "RLZ-FOREIGN"}],
            }
        ]
    }
    assert (
        stage3_mqc._validate_patch_pre(good_q50_patch, ctx.draft, owned_by_subject=owned_stage3)
        == []
    )
    assert any(
        "foreign_cover_id" in e
        for e in stage3_mqc._validate_patch_pre(
            bad_foreign_patch, ctx.draft, owned_by_subject=owned_stage3
        )
    )
    ctx_pub = Stage3Inputs(
        cfg=ctx.cfg,
        stage0=ctx.stage0,
        stage1=ctx.stage1,
        stage2=ctx.stage2,
        bridge=ctx.bridge,
        client=BatchModelClient(
            backend=_ScriptedBackend(replies=[good_q50_patch]), system_prompt="sys"
        ),
        draft=HandoffDraft(),
        provenance=ProvenanceLedger(),
    )
    assert (
        stage3_publish._run_writer_repair_round(
            ctx_pub, [{"target_id": inv_id, "message": "fix"}], 1
        )
        == []
    )
    be_mqc = _ScriptedBackend(replies=[bad_foreign_patch, good_q50_patch])
    ctx_mqc = Stage3Inputs(
        cfg=ctx.cfg,
        stage0=ctx.stage0,
        stage1=ctx.stage1,
        stage2=ctx.stage2,
        bridge=ctx.bridge,
        client=BatchModelClient(backend=be_mqc, system_prompt="sys"),
        draft=HandoffDraft(),
        provenance=ProvenanceLedger(),
    )
    mqc_pay = {"problems": [{"target_id": inv_id, "message": "fix"}], "affected": {}, "context": {}}
    pre_bad, _, _ = stage3_mqc._call_and_commit_patch(
        ctx_mqc, ("MQC REPAIR", "stage3_mqc_repair", "r2_a1", 2), mqc_pay
    )
    assert any("foreign_cover_id" in e for e in pre_bad), pre_bad
    pre_ok, ref_ok, _ = stage3_mqc._call_and_commit_patch(
        ctx_mqc, ("MQC REPAIR", "stage3_mqc_repair", "r2_a2", 2), mqc_pay
    )
    assert pre_ok == [] and ref_ok == []

    ck_path = write_post_mqc_checkpoint(
        tmp_path / "ck-inv-002a1g",
        build_post_mqc_checkpoint(
            CheckpointBuildInputs(
                round_num=1,
                run_id="r1",
                contract_path=ctx.cfg.contract_path,
                code_root=ctx.cfg.code_root,
                memory_root=ctx.cfg.memory_root,
                stage0=ctx.stage0,
                stage1=ctx.stage1,
                stage2=ctx.stage2,
                draft=ctx.draft,
                provenance=ProvenanceLedger(),
                logged_call_ids=[],
                code_tree_id="a" * 40,
                memory_tree_id="b" * 40,
            )
        ),
    )
    r_s0, r_s1, r_s2, r_draft, _, _ = restore_stage_objects(load_post_mqc_checkpoint(ck_path))
    assert r_s2.owned_entry_ids_by_inv[inv_id] == ["RLZ-000KJN", "RLZ-1A9CAN", "RLZ-Q50PP6"]
    assert r_s2.required_cover_ids_by_inv[inv_id] == ["RLZ-000KJN"]
    r_s0.bundle = {}
    r_s1.post_stage1_bundle = {}
    ctx_rest = Stage3Inputs(
        cfg=ctx.cfg,
        stage0=r_s0,
        stage1=r_s1,
        stage2=r_s2,
        bridge=ctx.bridge,
        client=BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys"),
        draft=r_draft,
        provenance=ProvenanceLedger(),
    )
    cev_rest = stage3_rejudge_context.resolve_subject_cover_evidence(ctx_rest, inv_id)
    assert cev_rest.owned_entry_ids == frozenset({"RLZ-000KJN", "RLZ-1A9CAN", "RLZ-Q50PP6"})
    assert cev_rest.required_cover_ids == ("RLZ-000KJN",)
    r_s2.owned_entry_ids_by_inv.clear()
    r_s2.required_cover_ids_by_inv.clear()
    cev_legacy = stage3_rejudge_context.resolve_subject_cover_evidence(ctx_rest, inv_id)
    assert cev_legacy.owned_entry_ids == frozenset({"RLZ-000KJN", "RLZ-1A9CAN", "RLZ-Q50PP6"})
    assert "RLZ-FOREIGN" not in cev_legacy.owned_entry_ids


def test_stage3_rejudgment_inv_002a1g_ownership_diffs_diagnostics_and_checkpoint(
    tmp_path: Path,
) -> None:
    """Part 4: INV-002A1G 3-owned / 1-required / 1-handoff incident, sibling sites, diagnostics & checkpoint."""
    cfg, inv_id, s0, s1, s2, draft = _setup_inv_002a1g_fixture(tmp_path)
    be = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": inv_id,
                        "disposition": "extended",
                        "diff_quote": "export function CatalogFeatureControl() { return syncRoleLaunch(); }",
                        "record_quote": "synchronized with role launch state",
                        "history_row": {
                            "subject": inv_id,
                            "disposition": "extended",
                            "reason": "Wrong handle shape.",
                            "covers": [{"id": "RLZ-000KJN"}, {"id": "s2-0001"}],
                        },
                    }
                ]
            },
            {
                "items": [
                    {
                        "id": inv_id,
                        "disposition": "extended",
                        "diff_quote": "export function CatalogFeatureControl() { return syncRoleLaunch(); }",
                        "record_quote": "synchronized with role launch state",
                        "history_row": {
                            "subject": inv_id,
                            "disposition": "extended",
                            "reason": "Updated launch control and attached new file.",
                            "covers": [{"id": "RLZ-000KJN"}, {"handoff": "s2-0001"}],
                        },
                    }
                ]
            },
        ]
    )
    ctx = Stage3Inputs(
        cfg=cfg,
        stage0=s0,
        stage1=s1,
        stage2=s2,
        bridge=cast(Any, _StubBridge(memory_root=cfg.memory_root, code_root=cfg.code_root)),
        client=BatchModelClient(backend=be, system_prompt="sys"),
        draft=draft,
        provenance=ProvenanceLedger(),
    )
    cev = stage3_rejudge_context.resolve_subject_cover_evidence(ctx, inv_id)
    assert cev.owned_entry_ids == frozenset({"RLZ-000KJN", "RLZ-1A9CAN", "RLZ-Q50PP6"})
    assert cev.required_cover_ids == ("RLZ-000KJN",)
    assert cev.existing_handoff_handles == frozenset({"s2-0001"})
    scoped_diffs = stage3_rejudge.build_rejudgment_diffs_for_ctx(ctx, inv_id)
    assert set(scoped_diffs) == {
        "src/RoleLaunchFeatures.tsx",
        "src/grammar/CatalogFeatureControl.tsx",
        "tests/catalog.test.ts",
    }

    stage3_rejudge._rejudge_one_invariant(ctx, inv_id, ("MF-1", "Check covers"), 2)
    assert len(be.requests) == 2
    first_prompt, reask_prompt = be.requests[0].user_prompt, be.requests[1].user_prompt
    assert '"owned_entry_ids":["RLZ-000KJN","RLZ-1A9CAN","RLZ-Q50PP6"]' in first_prompt
    assert '"required_cover_ids":["RLZ-000KJN"]' in first_prompt
    assert '"existing_handoff_handles":["s2-0001"]' in first_prompt
    assert "CatalogFeatureControl" in first_prompt
    assert "foreign_cover_id" in reask_prompt and "'s2-0001'" in reask_prompt
    assert "owned_entry_ids=['RLZ-000KJN', 'RLZ-1A9CAN', 'RLZ-Q50PP6']" in reask_prompt
    assert "existing_handoff_handles=['s2-0001']" in reask_prompt
    assert '{"handoff":"<handle>"}' in reask_prompt
    h_after = next(h for h in draft.history if h["subject"] == inv_id)
    expected_covers = [{"id": "RLZ-000KJN"}, {"handoff": "s2-0001"}, "RLZ-1A9CAN"]
    assert h_after["covers"] == expected_covers
    assert {"id": "RLZ-FOREIGN"} not in h_after["covers"]
    assert {"handoff": "s2-noside"} not in h_after["covers"]

    # Prewrite alignments must NOT re-insert non-sidecar handles (s2-noside) or foreign covers.
    stage3_mqc._run_prewrite_alignments(ctx, draft)
    h_live = next(h for h in draft.history if h["subject"] == inv_id)
    assert h_live["covers"] == expected_covers
    # Even if a non-sidecar handle was placed on a row, sync_attached_invariant_covers prunes it.
    h_live["covers"].append({"handoff": "s2-noside"})
    stage3_mqc._run_prewrite_alignments(ctx, draft)
    h_pruned = next(h for h in draft.history if h["subject"] == inv_id)
    assert h_pruned["covers"] == expected_covers

    _assert_inv_002a1g_diagnostics_and_duplicates(ctx, inv_id, cev)
    _assert_inv_002a1g_siblings_and_checkpoint(tmp_path, ctx, inv_id)
    _assert_c04_and_c06_guards(tmp_path, ctx)


def _assert_c04_and_c06_guards(tmp_path: Path, ctx: Stage3Inputs) -> None:
    # C-04 (a): Absent maps/sidecars must NOT authorize mutable ex.covers (string or object).
    bare_cfg = _make_cfg(tmp_path / "bare_no_auth")
    bare_draft = HandoffDraft(
        history=[
            {
                "subject": "INV-BARE01",
                "disposition": "extended",
                "reason": "Prior foreign covers.",
                "covers": ["RLZ-FOREIGN", {"id": "RLZ-OBJFOR"}],
            }
        ]
    )
    bare_ctx = Stage3Inputs(
        cfg=bare_cfg,
        stage0=_make_stage0(bundle={}),
        stage1=Stage1Result(post_stage1_bundle={}),
        stage2=Stage2Result(),
        bridge=ctx.bridge,
        client=BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys"),
        draft=bare_draft,
        provenance=ProvenanceLedger(),
    )
    bare_cev = stage3_rejudge_context.resolve_subject_cover_evidence(bare_ctx, "INV-BARE01")
    assert bare_cev.owned_entry_ids == frozenset()
    for bad_cov in (["RLZ-FOREIGN"], [{"id": "RLZ-OBJFOR"}]):
        probs = stage2_dtos.validate_covers_ownership(
            bad_cov,
            subject="INV-BARE01",
            owned_entry_ids=bare_cev.owned_entry_ids,
            owned_handoff_handles=bare_cev.existing_handoff_handles,
            disposition="extended",
        )
        assert len(probs) == 1 and probs[0].code == "foreign_cover_id"

    # C-04 (b): sidecar_owned_entry_ids confines paths under onboarding/ against .., NUL, abs, symlinks.
    conf_mem = tmp_path / "confine_mem"
    outside = tmp_path / "outside_secret.json"
    _write_json(
        outside,
        {
            "schema": "ar-sidecar/v1",
            "path": "secret.py",
            "realizes": [{"id": "RLZ-ESCAPE", "invariant": "INV-CONF01"}],
            "proves": [],
        },
    )
    onb = conf_mem / "onboarding"
    _write_json(
        onb / "src" / "good.py.json",
        {
            "schema": "ar-sidecar/v1",
            "path": "src/good.py",
            "realizes": [{"id": "RLZ-SAFE01", "invariant": "INV-CONF01"}],
            "proves": [],
        },
    )
    (onb / "link.py.json").symlink_to(outside)
    for bad_path in ("../../outside_secret", "src/a\x00b.py", "/etc/passwd", "link.py"):
        with pytest.raises(HarnessAbort) as exc:
            stage3_rejudge_context.sidecar_owned_entry_ids(conf_mem, "INV-CONF01", [bad_path])
        assert exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT
    assert stage3_rejudge_context.sidecar_owned_entry_ids(
        conf_mem, "INV-CONF01", ["src/good.py"]
    ) == frozenset({"RLZ-SAFE01"})

    # C-04 (c) + C-06: scratch-only INV-SCRATCH (omitted from stored_base_by_id & unrelated non-empty known).
    scr_cfg = _make_cfg(tmp_path / "scratch_only")
    _write_json(
        scr_cfg.memory_root / "knowledge" / "invariants" / "INV-SCRATCH-rule.json",
        {
            "schema": "ar-invariant/v1",
            "id": "INV-SCRATCH",
            "title": "Scratch only rule",
            "statement": "Scratch rule stays anchored to src/ScratchOnly.py.",
            "revision": 1,
            "realizedIn": ["src/ScratchOnly.py::check"],
            "origin": {"task": "260715-CFGUI"},
        },
    )
    _write_json(
        scr_cfg.memory_root / "onboarding" / "src" / "ScratchOnly.py.json",
        {
            "schema": "ar-sidecar/v1",
            "path": "src/ScratchOnly.py",
            "realizes": [{"id": "RLZ-SCR001", "invariant": "INV-SCRATCH"}],
            "proves": [],
        },
    )
    be_scr = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": "INV-SCRATCH",
                        "disposition": "moved",
                        "history_row": {
                            "subject": "INV-SCRATCH",
                            "disposition": "moved",
                            "reason": "Re-anchored scratch-stored invariant.",
                            "covers": [{"id": "RLZ-SCR001"}],
                        },
                    }
                ]
            }
        ]
    )
    scr_ctx = Stage3Inputs(
        cfg=scr_cfg,
        stage0=_make_stage0(
            bundle={}, file_diffs={"src/ScratchOnly.py": "+def check(): return True\n"}
        ),
        stage1=Stage1Result(post_stage1_bundle={}),
        stage2=Stage2Result(invariant_outcomes={"INV-OTHER1": {"disposition": "no_impact"}}),
        bridge=ctx.bridge,
        client=BatchModelClient(backend=be_scr, system_prompt="sys"),
        draft=HandoffDraft(),
        provenance=ProvenanceLedger(),
    )
    owned_scr = stage3_rejudge_context.collect_stage3_owned_map(
        scr_ctx,
        {"upsert_history": [{"subject": "INV-SCRATCH", "disposition": "moved"}]},
    )
    assert owned_scr == {"INV-SCRATCH": frozenset({"RLZ-SCR001"})}

    rows, _, _ = stage3_rejudge._execute_rejudgments(
        scr_ctx,
        [
            {"subject": "INV-SCRATCH", "trigger": "MF-SCR", "reason": "scratch stored"},
            {"subject": "INV-NOPE00", "trigger": "MF-NOPE", "reason": "unknown"},
        ],
        2,
    )
    assert [r["subject"] for r in rows] == ["INV-SCRATCH"]
    assert "INV-SCRATCH" in scr_ctx.stage2.invariant_outcomes
    assert "INV-NOPE00" not in scr_ctx.stage2.invariant_outcomes
