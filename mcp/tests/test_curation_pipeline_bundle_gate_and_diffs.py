"""Unit and integration tests for bundle completeness gating and diff-truncation integrity."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any, cast

import pytest
from agents_remember.application.curation_pipeline import bundle_gate
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.config import HarnessAbort, StopReason
from agents_remember.application.curation_pipeline.draft import HandoffDraft, ProvenanceLedger
from agents_remember.application.curation_pipeline.prompts import StagePromptContext
from agents_remember.application.curation_pipeline.stage0 import prep as stage0_prep
from agents_remember.application.curation_pipeline.stage1 import cards as stage1_cards
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Inputs
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.curation_pipeline.stage2 import knowledge as stage2_knowledge
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    Stage2Inputs,
    Stage2Result,
)
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleRequest,
    build_for_request,
)
from agents_remember.kernel.canonical_json import canonical_json_bytes
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
from curation_pipeline_test_support import (
    INTEGRITY_LAYOUT,
    _make_cfg,
    _make_stage0,
    _ScriptedBackend,
    _StubBridge,
    write_leaf_enclosure,
    write_text_files,
)
from knowledge_writer_test_support import commit_all
from test_knowledge_worklist import (
    DATA,
    DATA_V1,
    LINES,
    LINES_V1,
    OTHER,
    OTHER_V1,
    REVIEW,
    REVIEW_V1,
    TESTS,
    TESTS_V1,
    World,
    base_memory,
)
from test_knowledge_worklist import _init as init_repository


def _make_world(tmp_path: Path) -> World:
    world = World(root=tmp_path, code=tmp_path / "code", memory=tmp_path / "memory")
    init_repository(world.code)
    world.code_base = world.code_commit(
        {REVIEW: REVIEW_V1, OTHER: OTHER_V1, TESTS: TESTS_V1, LINES: LINES_V1, DATA: DATA_V1}
    )
    init_repository(world.memory)
    world.memory_base = world.memory_commit(base_memory(world, world.code_base), world.code_base)
    return world


def _assert_unit_completeness_cases() -> None:
    bundle_gate.require_complete_bundle(
        {"state": "complete", "incomplete": [], "obligations": {"incomplete": False}},
        stage="unit",
    )
    bad_cases: tuple[tuple[dict[str, Any], tuple[str, ...]], ...] = (
        (
            {
                "state": "incomplete",
                "incomplete": [{"input": "K_B", "detail": "sidecar failed parse"}],
                "obligations": {},
            },
            ("incomplete", "K_B", "sidecar failed parse"),
        ),
        (
            {
                "state": "complete",
                "incomplete": [{"input": "C", "detail": "missing code tree"}],
                "obligations": {},
            },
            ("C", "missing code tree"),
        ),
        (
            {"state": "complete", "incomplete": ["", "   "], "obligations": {}},
            ("incomplete", "<blank incomplete entry>"),
        ),
        (
            {"state": "complete"},
            ("obligations missing or non-mapping",),
        ),
        (
            {"state": "complete", "obligations": ["bad"]},
            ("obligations missing or non-mapping",),
        ),
        (
            {
                "state": "complete",
                "obligations": {"incomplete": True, "incompleteReason": "deferral read error"},
            },
            ("obligations degraded", "incomplete=True", "deferral read error"),
        ),
        (
            {"state": "complete", "obligations": {"state": "degraded"}},
            ("obligations degraded", "state='degraded'"),
        ),
    )
    for bad_bundle, expected_tokens in bad_cases:
        with pytest.raises(HarnessAbort) as exc:
            bundle_gate.require_complete_bundle(bad_bundle, stage="check")
        assert exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT
        for tok in expected_tokens:
            assert tok in exc.value.detail


def _assert_stage1_bundle_gate(cfg: Any) -> None:
    br_s1 = _StubBridge(
        cfg.memory_root,
        cfg.code_root,
        bundle={
            "state": "incomplete",
            "incomplete": [{"input": "K_C", "detail": "broken card"}],
            "obligations": {},
        },
    )
    s0_ok = _make_stage0(bundle={"state": "complete", "obligations": {"worklistItems": []}})
    cl = BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys")
    with pytest.raises(HarnessAbort) as s1_exc:
        stage1_cards.run_stage1(
            Stage1Inputs(cfg, s0_ok, cast(Any, br_s1), cl, HandoffDraft(), ProvenanceLedger())
        )
    assert s1_exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT
    assert "stage1.post_stage1" in s1_exc.value.detail


def _assert_stage0_and_stage1_bundle_gates(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _make_cfg(root)
    monkeypatch.setattr(stage0_prep, "capture_file_diffs", lambda _r, _b: ([], {}))
    monkeypatch.setattr(stage0_prep, "leaf_document_ref", lambda _c: "leaf.json")
    bad_degraded = {
        "state": "complete",
        "obligations": {
            "worklistItems": [],
            "incomplete": True,
            "incompleteReason": "obligations boom",
        },
    }
    br_init = _StubBridge(cfg.memory_root, cfg.code_root, bundle=bad_degraded)
    with pytest.raises(HarnessAbort) as s0_init_exc:
        stage0_prep.run_stage0(cfg, cast(Any, br_init), system_prompt="sys", prompt_budget=64_000)
    assert s0_init_exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT
    assert "stage0.initial" in s0_init_exc.value.detail

    class _SeqBridge(_StubBridge):
        def __init__(self, bundles: list[dict[str, Any]], **kw: Any) -> None:
            super().__init__(cfg.memory_root, cfg.code_root, **kw)
            self._bundles = list(bundles)

        def build_bundle(self) -> dict[str, Any]:
            self.calls.append(("build_bundle", None))
            return self._bundles.pop(0)

    ov = cfg.memory_root / "onboarding" / "overview.md"
    ov.parent.mkdir(parents=True, exist_ok=True)
    ov.write_text("# Ov\n\n## A\n\n- Cited [1]\n\nTrailing prose.\n", encoding="utf-8")
    good_ov = {
        "state": "complete",
        "gitMeta": {"baseCommit": "abc"},
        "obligations": {
            "worklistItems": [],
            "referenceAnchors": {
                "bySidecar": [{"sidecar": "onboarding/overview.json", "document": "overview.md"}]
            },
        },
    }
    with pytest.raises(HarnessAbort) as s0_rel_exc:
        stage0_prep.run_stage0(
            cfg,
            cast(Any, _SeqBridge([good_ov, bad_degraded])),
            system_prompt="sys",
            prompt_budget=64_000,
        )
    assert "stage0.post_overview_relocation" in s0_rel_exc.value.detail

    class _MatSeqBridge(_SeqBridge):
        def materialize_assumptions(self) -> dict[str, Any]:
            return {"ok": True, "wrote": True}

    clean_b = {
        "state": "complete",
        "gitMeta": {"baseCommit": "abc"},
        "obligations": {"worklistItems": []},
    }
    with pytest.raises(HarnessAbort) as s0_mat_exc:
        stage0_prep.run_stage0(
            cfg,
            cast(Any, _MatSeqBridge([clean_b, bad_degraded])),
            system_prompt="sys",
            prompt_budget=64_000,
        )
    assert "stage0.post_assumption_materialization" in s0_mat_exc.value.detail
    _assert_stage1_bundle_gate(cfg)


def test_bundle_completeness_gate_rejects_incomplete_and_degraded_every_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Incomplete/degraded bundles abort before bundle write on bridge, Stage 0, and Stage 1."""
    _assert_unit_completeness_cases()
    code, mem = tmp_path / "code", tmp_path / "mem"
    init_repository(code)
    write_text_files(code, {"src/a.py": "X = 1\n"})
    code_base = commit_all(code, "base code")
    init_repository(mem)
    write_text_files(
        mem,
        {
            ".gitignore": ".agents-remember/\n",
            LAYOUT_MARKER_PATH: INTEGRITY_LAYOUT,
            "onboarding/overview.md": "# Overview\n",
            "knowledge/invariants/INV-BAD-INVALID-FILENAME.json": "{not valid json",
        },
    )
    mem_base = commit_all(mem, f"base mem\n\nCode-Commit: {code_base}")
    _, real_cfg = write_leaf_enclosure(tmp_path / "real_enc", (code, mem), (code_base, mem_base))
    real_bridge = InProcessARBridge(real_cfg, refresh_briefs=False, admission_verified=True)
    with pytest.raises(HarnessAbort) as real_exc:
        real_bridge.build_bundle()
    assert real_exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT
    assert "state='incomplete'" in real_exc.value.detail and "K_B" in real_exc.value.detail
    assert not real_bridge._bundle_path.exists()
    _assert_stage0_and_stage1_bundle_gates(tmp_path / "s0", monkeypatch)


def test_diff_truncation_dogfood_marker_and_empty_unclamped_guard() -> None:
    """Source lines mentioning '[diff clamped]' or explicit diffTruncated=False never false-clamp."""
    clamped_bundle = {"truncationReason": "diff_text_clamped"}
    dogfood_entry = {
        "diffTruncated": False,
        "diffText": '@@ -1,2 +1,3 @@\n+_CLAMPED_MARKER = "[diff clamped]"\n+x = 1\n',
    }
    assert bundle_gate.is_diff_clamped(dogfood_entry, clamped_bundle) is False
    assert (
        bundle_gate.is_diff_clamped(
            {"diffText": "@@ -1,2 +1,2 @@\n+x = 1\n[diff clamped]\n"}, clamped_bundle
        )
        is True
    )
    assert bundle_gate.is_diff_clamped({"diffText": "[diff clamped]"}, clamped_bundle) is True
    assert (
        bundle_gate.is_diff_clamped({"diffText": "", "diffTruncated": False}, clamped_bundle)
        is False
    )
    assert bundle_gate.is_diff_clamped({"diffText": ""}, clamped_bundle) is True

    # Multi-hunk invariant row: unclamped hunk 1 must NOT hide clamped hunk 2 missing file_diffs.
    hunks = [
        {"path": "pkg/a.py", "diffText": "@@ -1,2 +1,2 @@\n-a\n+b\n", "diffTruncated": False},
        {
            "path": "pkg/a.py",
            "diffBlockHeader": "@@ -20,2 +20,2 @@",
            "diffText": "@@ -20,2 +20,2 @@\n+x\n[diff clamped]\n",
            "diffTruncated": True,
        },
    ]
    for blank_diffs in ({}, {"pkg/a.py": ""}, {"pkg/a.py": "   \n"}):
        with pytest.raises(HarnessAbort) as exc:
            bundle_gate.resolve_invariant_hunk_diffs(
                "INV-AAAAAA", hunks, ["pkg/a.py"], blank_diffs, bundle=clamped_bundle
            )
        assert exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT


def _build_real_clamped_bundle(tmp_path: Path) -> tuple[dict[str, Any], str]:
    world = _make_world(tmp_path / "w")
    expanded = REVIEW_V1.replace(
        "    return path not in LISTED\n",
        "".join(f"    # padding line {i:02d} {'z' * 40}\n" for i in range(25))
        + "    sentinel_past_clamp = True\n"
        + "    return path not in LISTED\n",
    )
    candidate = world.code_commit({REVIEW: expanded})
    _, real_diffs = stage0_prep.capture_file_diffs(world.code, world.code_base)
    req = BundleRequest(
        code_repository=world.code,
        base=world.code_base,
        candidate=candidate,
        memory_repository=world.memory,
        memory_base=world.memory_base,
        memory_candidate="HEAD",
        owner="261112-BUG-L120",
    )
    normal, _ = build_for_request(req)
    cap = len(canonical_json_bytes(normal.document)) - 400
    capped, _ = build_for_request(dataclasses.replace(req, max_bundle_bytes=cap))
    assert capped.document["truncated"] is True
    assert capped.document["truncationReason"] == "diff_text_clamped"
    clamped_hunk = capped.document["linkedItems"][0]["hunks"][0]
    assert clamped_hunk["diffTruncated"] is True
    assert "sentinel_past_clamp" not in clamped_hunk["diffText"]
    return dict(capped.document), real_diffs[REVIEW]


def _run_clamped_unexplained_attach(
    cfg: Any, bundle: dict[str, Any], full_diff: str, *, diff_quote: str
) -> tuple[BatchModelClient, HandoffDraft]:
    hunk_id = bundle["unexplainedHunks"][0]["rowSubject"]
    be = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": hunk_id,
                        "decision": "attach",
                        "diff_quote": diff_quote,
                        "record_quote": "Sentinel past clamp must remain enforced.",
                        "reason": "Enforces rule.",
                        "entries": [
                            {
                                "id": "att-past-clamp",
                                "invariant_id": "INV-AAAAAA",
                                "keep": ["statement"],
                                "target": [
                                    {
                                        "path": REVIEW,
                                        "locator": {"kind": "file"},
                                        "rationale": "Enforces sentinel.",
                                    }
                                ],
                                "proofs": [
                                    {"test": "tests/t.py::test_s", "facet": "checks sentinel"}
                                ],
                            }
                        ],
                        "records": [],
                        "history_rows": [],
                    }
                ]
            }
        ]
    )
    cl = BatchModelClient(backend=be, system_prompt="sys")
    draft, prov, s2_res = HandoffDraft(), ProvenanceLedger(), Stage2Result()
    inp = Stage2Inputs(
        cfg, _make_stage0(bundle=bundle, file_diffs={REVIEW: full_diff}), bundle, cl, draft, prov
    )
    stage2_knowledge._run_unexplained(
        inp,
        s2_res,
        StagePromptContext(leaf_id="L120", task_doc_ref="leaf.json"),
        stage2_dtos.LocalHandleAllocator(run_tag="s2a"),
    )
    return cl, draft


def _assert_clamped_unexplained_hunk_grounding(cfg: Any) -> None:
    hunk_id = "hunk:sha256:" + ("a" * 64)
    multi_diff = (
        "@@ -1,3 +1,6 @@ def first():\n"
        "+    # early line\n"
        "+    sentinel_past_clamp = True\n"
        "@@ -50,2 +53,3 @@ def second():\n"
        "+    hunk2_only_token = 999\n"
    )
    unexp_bundle = {
        "state": "complete",
        "truncated": True,
        "truncationReason": "diff_text_clamped",
        "obligations": {"worklistItems": []},
        "invariantCatalog": {
            "INV-AAAAAA": {
                "id": "INV-AAAAAA",
                "title": "Rule",
                "statement": "Sentinel past clamp must remain enforced.",
            }
        },
        "unexplainedHunks": [
            {
                "rowSubject": hunk_id,
                "coverageState": "covered",
                "path": REVIEW,
                "diffBlockHeader": "@@ -1,3 +1,6 @@",
                "baseSpan": [2, 1],
                "candidateSpan": [2, 3],
                "diffText": "@@ -1,3 +1,6 @@\n+    # early line\n[diff clamped]\n",
                "diffTruncated": True,
            }
        ],
    }
    cl_bad, draft_bad = _run_clamped_unexplained_attach(
        cfg, unexp_bundle, multi_diff, diff_quote="hunk2_only_token = 999"
    )
    assert cl_bad.telemetry.quote_downgrades == 1 and draft_bad.entries == []

    cl_ok, draft_ok = _run_clamped_unexplained_attach(
        cfg, unexp_bundle, multi_diff, diff_quote="sentinel_past_clamp = True"
    )
    assert cl_ok.telemetry.quote_downgrades == 0
    assert len(draft_ok.entries) == 1 and draft_ok.entries[0]["invariant_id"] == "INV-AAAAAA"

    for blank_diff in ({}, {REVIEW: "  "}):
        with pytest.raises(HarnessAbort) as u_exc:
            stage2_knowledge._collect_unexplained_items(
                Stage2Inputs(
                    cfg,
                    _make_stage0(bundle=unexp_bundle, file_diffs=blank_diff),
                    unexp_bundle,
                    cl_ok,
                    HandoffDraft(),
                    ProvenanceLedger(),
                )
            )
        assert u_exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT


def test_diff_truncation_uses_full_stage0_diffs_and_hunk_scoped_grounding(
    tmp_path: Path,
) -> None:
    """Clamped diffs use full stage0.file_diffs, fail closed when blank, and ground per hunk."""
    capped, full_diff = _build_real_clamped_bundle(tmp_path)
    cfg = _make_cfg(tmp_path / "s2")
    s0_full = _make_stage0(bundle=capped, file_diffs={REVIEW: full_diff})
    raw_invs, _ = stage2_knowledge._collect_invariant_rows(
        Stage2Inputs(cfg, s0_full, capped, cast(Any, object()), HandoffDraft(), ProvenanceLedger()),
        Stage2Result(),
    )
    inv_row = raw_invs["INV-AAAAAA"]
    assert "sentinel_past_clamp" in inv_row["_raw_diffs"][REVIEW]
    assert "[diff clamped]" not in inv_row["facts"]["hunks"][0]["diffText"]

    for missing in ({}, {REVIEW: "  \n"}):
        with pytest.raises(HarnessAbort) as inv_exc:
            stage2_knowledge._collect_invariant_rows(
                Stage2Inputs(
                    cfg,
                    _make_stage0(bundle=capped, file_diffs=missing),
                    capped,
                    cast(Any, object()),
                    HandoffDraft(),
                    ProvenanceLedger(),
                ),
                Stage2Result(),
            )
        assert inv_exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT
    _assert_clamped_unexplained_hunk_grounding(cfg)
