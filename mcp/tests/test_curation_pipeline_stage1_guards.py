"""Unit tests for Stage 1 citation source guards, withdrawn refs, traces, and diff fallbacks."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from agents_remember.application.curation_pipeline.assembler import (
    HandoffDraft,
    ProvenanceLedger,
)
from agents_remember.application.curation_pipeline.batching import (
    BatchModelClient,
    CallRecord,
)
from agents_remember.application.curation_pipeline.config import (
    PipelineARSettings,
    PipelineConfig,
)
from agents_remember.application.curation_pipeline.prompts import (
    StagePromptContext,
    build_stage1_cards_prompt,
    build_stage2a_knowledge_prompt,
    build_system_contract,
    sanitize_prompt_text,
)
from agents_remember.application.curation_pipeline.stage0 import prep as stage0_prep
from agents_remember.application.curation_pipeline.stage1 import cards as stage1_cards
from agents_remember.application.curation_pipeline.stage1.cards import (
    Stage1Result,
)
from agents_remember.models.curation_pipeline import LLMCallResult
from curation_pipeline_test_support import (
    _make_cfg,
    _make_stage0,
)


def test_citation_source_guard_and_pass2_unresolved_monotonicity(tmp_path: Path) -> None:
    """Source prefix/path guard pre-write, dry_run=True authoring preflight, and unresolved monotonicity."""
    code_root = tmp_path / "code"
    mem_root = tmp_path / "mem"
    out_dir = tmp_path / "out"
    (code_root / "mcp" / "tests").mkdir(parents=True)
    (code_root / "mcp" / "tests" / "test_knowledge_curation_bundle.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    (code_root / "mcp" / "tests" / "test_other.py").write_text(
        "def test_b():\n    assert True\n", encoding="utf-8"
    )
    out_dir.mkdir()

    # prompt forbids scheme prefixes and shows bare repo-relative syntax.
    p = build_stage1_cards_prompt([{"card_rel": "onboarding/overview.md"}])
    assert "NEVER use scheme prefixes like `code:`" in p

    # Prefixed code:mcp/tests/... source token rejected pre-write (with and without code_root).
    orig = "# Overview\n\n## Evidence\n\n- Old note. [1]\n"
    prefixed_decision = {
        "action": "update",
        "targeted_hunks": [
            {
                "find": "- Old note. [1]",
                "replace": (
                    "\n| Finding | Anchor | Source |\n| --- | --- | --- |\n"
                    "| Bundle note. [1] | n/a | code:mcp/tests/test_knowledge_curation_bundle.py |\n"
                ),
            }
        ],
    }
    bad_pref = stage1_cards.validate_card_decision(orig, prefixed_decision)
    assert not bad_pref.ok and bad_pref.error is not None and "scheme prefix" in bad_pref.error

    # Nonexistent file rejected when code_root supplied.
    missing_decision = {
        "action": "update",
        "targeted_hunks": [
            {
                "find": "- Old note. [1]",
                "replace": (
                    "\n| Finding | Anchor | Source |\n| --- | --- | --- |\n"
                    "| Missing note. [1] | n/a | mcp/tests/does_not_exist.py |\n"
                ),
            }
        ],
    }
    bad_path = stage1_cards.validate_card_decision(orig, missing_decision, code_root=code_root)
    assert not bad_path.ok and bad_path.error is not None and "does not exist" in bad_path.error

    # Semicolon-separated backtick-stripped bare paths pass with code_root.
    good_decision = {
        "action": "update",
        "targeted_hunks": [
            {
                "find": "- Old note. [1]",
                "replace": (
                    "\n| Finding | Anchor | Source |\n| --- | --- | --- |\n"
                    "| Good note. [1] | n/a | `mcp/tests/test_knowledge_curation_bundle.py`; "
                    "mcp/tests/test_other.py:1-2 |\n"
                ),
            }
        ],
    }
    assert stage1_cards.validate_card_decision(orig, good_decision, code_root=code_root).ok

    # _dry_run_authoring_clean ignores stale on dry_run=True, catches authoring errors.
    assert stage1_cards._dry_run_authoring_clean(
        {"ok": False, "stale": [{"field": "references.1"}]}
    )
    assert not stage1_cards._dry_run_authoring_clean(
        {"ok": False, "unresolvedTargets": [{"card": "onboarding/a.md", "text": "code:x.py"}]}
    )
    assert not stage1_cards._dry_run_authoring_clean(
        {"ok": False, "refused": [{"card": "onboarding/a.md", "reason": "dup"}]}
    )

    # sidecar unresolved monotonicity ignores pre-existing carried debt, fails on NEW unresolved.
    card_rel = "onboarding/mcp/src/agents_remember/application/overview.md"
    card_path = mem_root / card_rel
    card_path.parent.mkdir(parents=True)
    card_path.write_text("# Overview\n\n## Evidence\n\n- Kept. [1]\n", encoding="utf-8")
    sidecar_path = card_path.with_suffix(".json")
    sidecar_path.write_text(
        json.dumps(
            {
                "references": {
                    "1": {"targets": [{"kind": "unresolved", "text": "carried-debt"}]},
                }
            }
        ),
        encoding="utf-8",
    )
    pre_snap = {card_rel: stage1_cards._sidecar_unresolved_targets(mem_root, card_rel)}
    assert pre_snap[card_rel] == {("1", "carried-debt")}

    # Carried debt alone stays clean.
    same_reply = stage1_cards._augment_new_unresolved(
        {"ok": True, "unresolvedTargets": []}, mem_root, [card_rel], pre_snap
    )
    assert stage1_cards.citation_fix_clean(same_reply)

    # New R22.3 unresolved target (refs 545) injected on disk -> FAILS citation_fix_clean!
    sidecar_path.write_text(
        json.dumps(
            {
                "references": {
                    "1": {"targets": [{"kind": "unresolved", "text": "carried-debt"}]},
                    "545": {
                        "targets": [
                            {
                                "kind": "unresolved",
                                "text": "code:mcp/tests/test_knowledge_curation_bundle.py",
                            }
                        ]
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    leaked_reply = stage1_cards._augment_new_unresolved(
        {"ok": True, "unresolvedTargets": []}, mem_root, [card_rel], pre_snap
    )
    assert not stage1_cards.citation_fix_clean(leaked_reply)
    assert any(
        "code:mcp/tests/test_knowledge_curation_bundle.py" in str(u)
        for u in leaked_reply["unresolvedTargets"]
    )

    # _pass2_fix_and_repair runs dry_run=True BEFORE dry_run=False and repairs authoring first.
    cf_calls: list[bool] = []
    sidecar_path.write_text(
        json.dumps(
            {"references": {"1": {"targets": [{"kind": "unresolved", "text": "carried-debt"}]}}}
        ),
        encoding="utf-8",
    )

    class _PreflightBridge:
        def citation_fix(
            self, *, documents: list[str] | None = None, dry_run: bool = False
        ) -> dict[str, Any]:
            del documents
            cf_calls.append(dry_run)
            if dry_run and len(cf_calls) == 1:
                return {
                    "ok": False,
                    "stale": [{"path": "onboarding/x.json", "field": "references.9"}],
                    "unresolvedTargets": [
                        {
                            "card": card_rel,
                            "text": "code:mcp/tests/test_knowledge_curation_bundle.py",
                        }
                    ],
                }
            return {"ok": True, "refused": [], "unresolvedTargets": [], "stale": []}

    class _RepairBackend:
        profile_name = "stub"
        default_max_tokens = 16_384
        max_items_per_batch = 4

        def prompt_budget(self) -> int:
            return 200_000

        def complete_json(self, request: Any) -> Any:
            del request
            reply = {"items": [{"id": card_rel, "action": "keep", "summary": "ok"}]}
            return LLMCallResult(
                ok=True,
                raw_text=json.dumps(reply),
                parsed_json=reply,
                prompt_tokens=10,
                completion_tokens=10,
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
    s0 = stage0_prep.Stage0State(
        leaf_id="261130-FEA-L5",
        task_doc_rel_str="task.json",
        base_commit="abc",
        bundle={},
        pass1_citation_fix={"ok": True},
        file_diffs={},
        changed_files=[],
        verified_test_nodeids={},
        shared_prefix="",
        shared_diff_files=frozenset(),
    )
    res = stage1_cards.Stage1Result(edited_cards=[card_rel])
    ctx = stage1_cards._Stage1Context(
        cfg=cfg,
        stage0=s0,
        bridge=cast(Any, _PreflightBridge()),
        client=BatchModelClient(backend=cast(Any, _RepairBackend()), system_prompt="sys"),
        draft=HandoffDraft(),
        provenance=ProvenanceLedger(),
        result=res,
        card_calls={},
    )
    work = stage1_cards._CardWork(card_rel, card_path.read_text(encoding="utf-8"), {}, [], {})
    final_cf = stage1_cards._pass2_fix_and_repair(ctx, {card_rel: work}, pre_snap)
    assert stage1_cards.citation_fix_clean(final_cf)
    assert cf_calls == [True, True, False]


def test_withdrawn_refs_normalization_and_neutral_dropped_marker_hint() -> None:
    """Canonical withdrawn_refs normalization, neutral _check_markers hint, and contract text."""
    orig = (
        "# test_record_integrity\n\n## Lanes\n\n"
        "- The lane this module is registered in, so the fail-closed manifest admits it. "
        'Source caption: "mcp/tests/test_record_integrity.py" [17]\n'
    )
    # Dropping [17] without withdrawing returns a strictly neutral hint naming both options + pairing rule.
    dropped_decision = {
        "action": "update",
        "targeted_hunks": [
            {
                "find": (
                    "- The lane this module is registered in, so the fail-closed manifest admits it. "
                    'Source caption: "mcp/tests/test_record_integrity.py" [17]'
                ),
                "replace": (
                    "\n| Finding | Anchor | Source |\n| --- | --- | --- |\n"
                    "| The lane this module is registered in. | n/a | "
                    "mcp/tests/test-evidence-lanes.toml |\n"
                ),
            }
        ],
    }
    bad = stage1_cards.validate_card_decision(orig, dropped_decision, required_stale_refs={"17"})
    assert not bad.ok and bad.error is not None
    assert "['[17]']" in bad.error
    assert "Finding" in bad.error and "withdrawn_refs" in bad.error
    assert "never leave `[N]` in the card text when withdrawing it" in bad.error

    # Both ["[17]"] and ["17"] (and [17]) cleanly withdraw [17] when removed from card text.
    for raw_withdrawn in (["[17]"], ["17"], [17]):
        withdraw_decision = {
            "action": "update",
            "withdrawn_refs": raw_withdrawn,
            "targeted_hunks": [
                {
                    "find": (
                        "- The lane this module is registered in, so the fail-closed manifest admits it. "
                        'Source caption: "mcp/tests/test_record_integrity.py" [17]'
                    ),
                    "replace": "- The lane registration is tracked in the lane manifest.",
                }
            ],
        }
        ok = stage1_cards.validate_card_decision(
            orig, withdraw_decision, required_stale_refs={"17"}
        )
        assert ok.ok, ok.error

    # Bracket-strip normalization is counted in provenance; bare "17" is not.
    prov = ProvenanceLedger()
    stage1_cards._log_bracketed_withdrawn(
        "onboarding/mcp/tests/test_record_integrity.py.md", {"withdrawn_refs": ["[17]"]}, prov
    )
    stage1_cards._log_bracketed_withdrawn(
        "onboarding/mcp/tests/test_record_integrity.py.md", {"withdrawn_refs": ["17"]}, prov
    )
    assert len(prov.deterministic_alignments) == 1
    assert prov.deterministic_alignments[0]["kind"] == "normalize_withdrawn_ref_brackets"
    assert prov.deterministic_alignments[0]["raw"] == ["[17]"]

    # System contract clarifies new vs re-cited [N].
    contract_text = build_system_contract()
    assert (
        "Author NEW citations" in contract_text and "re-cite EXISTING stale `[N]`" in contract_text
    )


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

    # Case 1: post_stage1_bundle explicitly reports countedChange=False -> no_impact + alignment log.
    draft1, prov1 = HandoffDraft(), ProvenanceLedger()
    res1 = stage1_cards.Stage1Result(
        edited_cards=[card_rel],
        post_stage1_bundle={"obligations": {"worklistItems": [work_item]}},
    )
    ctx1 = stage1_cards._Stage1Context(
        cfg,
        _make_stage0(bundle={"obligations": {"worklistItems": [work_item]}}),
        cast(Any, object()),
        cast(Any, object()),
        draft1,
        prov1,
        res1,
        {card_rel: call},
    )
    stage1_cards._emit_onboarding_traces(ctx1, {card_rel: (orig_md, orig_sc)})
    assert draft1.history[0]["disposition"] == "no_impact"
    assert any(
        a["kind"] == "uncounted_card_edit_to_no_impact" and a["card"] == card_rel
        for a in prov1.deterministic_alignments
    )

    # Case 2: bundle omits countedChange -> fallback to AR counted_change downgrades mechanical shift.
    no_flag_item = {
        "kind": "onboarding_trace",
        "subject": "onboarding:mcp/tests/test-evidence-lanes.toml",
        "facts": {"cardPath": card_rel},
    }
    draft2, prov2 = HandoffDraft(), ProvenanceLedger()
    res2 = stage1_cards.Stage1Result(
        edited_cards=[card_rel],
        post_stage1_bundle={"obligations": {"worklistItems": [no_flag_item]}},
    )
    ctx2 = stage1_cards._Stage1Context(
        cfg,
        _make_stage0(bundle={"obligations": {"worklistItems": [no_flag_item]}}),
        cast(Any, object()),
        cast(Any, object()),
        draft2,
        prov2,
        res2,
        {card_rel: call},
    )
    stage1_cards._emit_onboarding_traces(ctx2, {card_rel: (orig_md, orig_sc)})
    assert draft2.history[0]["disposition"] == "no_impact"

    # Case 3: real Markdown edit stays 'updated'.
    md_path.write_bytes(orig_md + b"- Added new prewarm module.\n")
    draft3, prov3 = HandoffDraft(), ProvenanceLedger()
    res3 = stage1_cards.Stage1Result(
        edited_cards=[card_rel],
        post_stage1_bundle={"obligations": {"worklistItems": [no_flag_item]}},
    )
    ctx3 = stage1_cards._Stage1Context(
        cfg,
        _make_stage0(bundle={"obligations": {"worklistItems": [no_flag_item]}}),
        cast(Any, object()),
        cast(Any, object()),
        draft3,
        prov3,
        res3,
        {card_rel: call},
    )
    stage1_cards._emit_onboarding_traces(ctx3, {card_rel: (orig_md, orig_sc)})
    assert draft3.history[0]["disposition"] == "updated"
    assert not prov3.deterministic_alignments


def test_uncovered_unexplained_hunks_1_item_per_file_and_oversized_diff_fallback(
    tmp_path: Path,
) -> None:
    """uncovered hunks collapse to 1 item/file (2 not 297), emit traces, summarize huge diffs."""
    # Simulate many hunks across two files (295 in package-lock.json + 2 in panda.config.ts).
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

    # Oversized single-file diff falls back to compact structural summary + provenance entry.
    cfg = _make_cfg(tmp_path)
    huge_diff = "\n".join(
        f'@@ -{i * 10},3 +{i * 10},4 @@\n-  "pkg-{i}": "1.0.0",\n+  "pkg-{i}": "1.0.1",'
        for i in range(1, 2000)
    )
    prov = ProvenanceLedger()
    stage0 = _make_stage0(bundle=bundle, file_diffs={"dashboard/package-lock.json": huge_diff})
    client = SimpleNamespace(prompt_budget=4000)
    ctx = stage1_cards._Stage1Context(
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
        "OVERSIZED DIFF SUMMARY for dashboard/package-lock.json"
        in fitted.source_diffs["dashboard/package-lock.json"]
    )
    assert any(
        a["kind"] == "oversized_card_diff_summarized" and a["path"] == "dashboard/package-lock.json"
        for a in prov.deterministic_alignments
    )

    # _emit_onboarding_traces emits onboarding:<path> rows for both uncovered files.
    stage1_cards._emit_onboarding_traces(ctx, {}, trace_by_card=trace_by_card)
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
                "id": "onboarding/docs/reference/runtime-layout.md.md",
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
        "unexplained_hunks", [{"id": hunk_id, "subject": hunk_id}], pctx
    )
    assert unexp_prompt.count(hunk_id) >= 2
    assert "hunk:<sha256>" not in unexp_prompt
    assert sanitize_prompt_text(f"row {hunk_id} failed") == f"row {hunk_id} failed"
