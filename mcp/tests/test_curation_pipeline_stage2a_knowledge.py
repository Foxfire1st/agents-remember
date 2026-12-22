"""Unit tests for Stage 2A invariant triage, same-file screening, entries, and unexplained hunks."""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.config import HarnessAbort, StopReason
from agents_remember.application.curation_pipeline.draft import HandoffDraft, ProvenanceLedger
from agents_remember.application.curation_pipeline.prompts import (
    ENTRY_KEEP_NOTE,
    LEAF_FAMILY_DISPOSITIONS,
    LEAF_INVARIANT_DISPOSITIONS,
    StagePromptContext,
    build_stage2a_knowledge_prompt,
    build_stage3_repair_prompt,
    compact_json,
)
from agents_remember.application.curation_pipeline.stage2 import closure as stage2_closure
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.curation_pipeline.stage2 import knowledge as stage2_knowledge
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    Stage2Inputs,
    Stage2Result,
    exec_stage2_batch,
    load_same_file_live_invariants,
    run_stage2,
)
from agents_remember.application.curation_pipeline.stage2.relations import run_stage2b
from agents_remember.application.knowledge_write_route import WriteSubmission, leaf_write_report
from agents_remember.application.knowledge_writer import handoff as ar_handoff
from agents_remember.models.knowledge_files import unexplained as _unexp
from agents_remember.models.knowledge_files.history import (
    FAMILY_DISPOSITIONS,
    INVARIANT_DISPOSITIONS,
)
from agents_remember.models.knowledge_files.history_consolidation import (
    CONSOLIDATION_DISPOSITIONS,
)
from agents_remember.worktrees.worktree_contract import load_contract
from curation_pipeline_test_support import (
    _make_cfg,
    _make_stage0,
    _real_bundle_fixture,
    _ScriptedBackend,
)


def _entry_err(entry: Mapping[str, Any], subj: str, *, new_rule: bool) -> str | None:
    probs = stage2_dtos.validate_entry_problems(entry, subject=subj, new_rule=new_rule)
    return stage2_dtos.format_validation_problems(probs) if probs else None


def test_stage2_invariants_quote_downgrade_same_file_and_unexplained(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    inv_dir = cfg.memory_root / "knowledge" / "invariants"
    inv_dir.mkdir(parents=True)
    (inv_dir / "INV-1.json").write_text(
        json.dumps({"id": "INV-1", "title": "Rule 1", "statement": "Always validate inputs."}),
        encoding="utf-8",
    )
    (inv_dir / "INV-2.json").write_text(
        json.dumps({"id": "INV-2", "title": "Rule 2", "statement": "Never truncate prompts."}),
        encoding="utf-8",
    )
    sidecar = cfg.memory_root / "onboarding" / "src" / "a.py.json"
    sidecar.parent.mkdir(parents=True)
    sidecar.write_text(
        json.dumps({"realizes": [{"invariant": "INV-2", "id": "ENT-2", "role": "enforces"}]}),
        encoding="utf-8",
    )
    briefs, base_map = load_same_file_live_invariants(
        cfg.memory_root, ["src/a.py", "tests/test_a.py"]
    )
    assert "src/a.py" in briefs and "tests/test_a.py" not in briefs and "INV-2" in base_map

    bundle = {
        "obligations": {"worklistItems": []},
        "linkedItems": [
            {
                "worklistItemId": "WI-1",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-1",
                "anchors": [{"entryId": "ENT-1", "path": "src/a.py"}],
                "hunks": [{"path": "src/a.py"}],
            }
        ],
        "invariantCatalog": {
            "INV-1": {
                "id": "INV-1",
                "recordPath": "knowledge/invariants/INV-1.json",
                "title": "Rule 1",
                "statement": "Always validate inputs.",
            }
        },
        "unexplainedHunks": [
            {
                "coverageState": "covered",
                "identicalGroupId": "grp-1",
                "rowSubject": "hunk:src/a.py:10",
            },
            {
                "coverageState": "covered",
                "identicalGroupId": "grp-1",
                "rowSubject": "hunk:src/a.py:20",
            },
        ],
    }
    inv1_hrow = {
        "subject": "INV-1",
        "disposition": "changed",
        "effect": "strengthen",
        "reason": "Claimed change",
    }
    backend = _ScriptedBackend(
        replies=[
            # INV-1 batch asks for `changed` with ungrounded quotes -> triggers single-item re-ask.
            {
                "items": [
                    {
                        "id": "INV-1",
                        "disposition": "changed",
                        "diff_quote": "not_in_diff_at_all",
                        "record_quote": "not_in_record",
                        "reasoning": "Claimed change",
                        "history_row": inv1_hrow,
                    }
                ]
            },
            # Single-item re-ask still ungrounded -> downgraded fail-closed to `moved`.
            {
                "items": [
                    {
                        "id": "INV-1",
                        "disposition": "changed",
                        "diff_quote": "still_not_in_diff",
                        "record_quote": "still_not_in_record",
                        "reasoning": "Claimed change",
                        "history_row": inv1_hrow,
                    }
                ]
            },
            # Same-file INV-2 grounded `extended` accepted (and entries[] keep is NOT injected).
            {
                "items": [
                    {
                        "id": "src/a.py::INV-2",
                        "verdict": "extended",
                        "diff_quote": "def enforce_budget(): pass",
                        "record_quote": "Never truncate prompts.",
                        "reasoning": "Added budget check",
                        "entries": [
                            {
                                "id": "sf1",
                                "invariant_id": "INV-2",
                                "statement": "Never truncate prompts.",
                                "target": [
                                    {
                                        "path": "src/a.py",
                                        "locator": {"kind": "file"},
                                        "rationale": "Enforces prompt budget.",
                                    }
                                ],
                            }
                        ],
                        "history_row": {
                            "subject": "INV-2",
                            "disposition": "extended",
                            "reason": "Added budget check",
                        },
                    }
                ]
            },
            # Covered unexplained hunk (deduplicated to 1 by identicalGroupId).
            {
                "items": [
                    {"id": "hunk:src/a.py:10", "decision": "no_invariant", "reason": "routine"}
                ]
            },
        ]
    )
    client = BatchModelClient(backend=backend, system_prompt="sys")
    draft, prov = HandoffDraft(), ProvenanceLedger()
    s2 = run_stage2(
        Stage2Inputs(
            cfg,
            _make_stage0(bundle=bundle, file_diffs={"src/a.py": "+def enforce_budget(): pass\n"}),
            bundle,
            client,
            draft,
            prov,
        )
    )
    assert s2.invariant_outcomes["INV-1"]["disposition"] == "moved"
    assert client.telemetry.item_reasks == 1
    assert client.telemetry.quote_downgrades == 1
    assert "INV-2" in s2.same_file_flagged
    assert "keep" not in draft.entries[0]
    assert any(h["subject"] == "hunk:src/a.py:10" for h in draft.history)
    assert any(h["subject"] == "hunk:src/a.py:20" for h in draft.history)
    assert s2.max_brief_chars_observed > 0
    assert s2.max_single_brief_chars_observed > 0
    assert s2.to_summary()["maxBriefCharsObserved"] == s2.max_brief_chars_observed
    assert client.calls[-1].brief_chars == s2.max_brief_chars_observed
    assert client.calls[-1].to_document()["briefChars"] == s2.max_brief_chars_observed
    _assert_brief_telemetry_and_malformed_nested_retries(tmp_path)


def _assert_brief_telemetry_and_malformed_nested_retries(tmp_path: Path) -> None:
    """Brief-size telemetry across Stage 2A/2B + bounded typed retry/refusal on malformed nested values."""
    events: list[dict[str, Any]] = []

    class _Sink:
        def emit(self, event: Mapping[str, Any]) -> None:
            events.append(dict(event))

    cfg = replace(_make_cfg(tmp_path / "tel"), event_sink=_Sink())
    fam_bundle = {
        "obligations": {"worklistItems": []},
        "familyCatalog": {
            "FAM-1": {
                "id": "FAM-1",
                "title": "Prompt family",
                "guarantee": "Bounds every prompt strictly within configured limits.",
                "members": ["INV-1"],
                "status": "accepted",
            }
        },
        "invariantCatalog": {
            "INV-1": {
                "id": "INV-1",
                "title": "Strict cap",
                "statement": "Never exceed maxItemsPerBatch.",
            }
        },
        "unexplainedHunks": [
            {"coverageState": "covered", "rowSubject": "hunk:src/x.py:1", "path": "src/x.py"}
        ],
    }
    be_tel = _ScriptedBackend(
        replies=[
            {"items": [{"id": "hunk:src/x.py:1", "decision": "no_invariant", "reason": "local"}]},
            {
                "items": [
                    {
                        "id": "FAM-1",
                        "disposition": "no_impact",
                        "history_row": {
                            "subject": "FAM-1",
                            "disposition": "no_impact",
                            "examined": ["INV-1"],
                            "reason": "unchanged",
                        },
                    }
                ]
            },
        ]
    )
    cl_tel = BatchModelClient(backend=be_tel, system_prompt="sys", event_sink=cfg.event_sink)
    s2_tel = run_stage2(
        Stage2Inputs(
            cfg,
            _make_stage0(bundle=fam_bundle),
            fam_bundle,
            cl_tel,
            HandoffDraft(),
            ProvenanceLedger(),
        )
    )
    measured = [e for e in events if e.get("kind") == "candidate_briefs_measured"]
    assert {e["briefKind"] for e in measured} == {"invariants", "families"}
    assert s2_tel.max_brief_chars_observed == max(e["briefChars"] for e in measured)
    assert all(
        c.brief_chars > 0 and c.to_document()["briefChars"] == c.brief_chars for c in cl_tel.calls
    )

    # Malformed nested values (int 1, dict {}) enter bounded typed validation/retry/refusal (ZERO TypeError).
    pctx = StagePromptContext(leaf_id="261210-GCP-L3", task_doc_ref="leaf.json")
    for bad_val in (1, {}):
        # 1) covers malformed -> single-item re-ask surfaces invalid_covers_shape -> valid retry passes.
        be_cov = _ScriptedBackend(
            replies=[
                {
                    "items": [
                        {
                            "id": "INV-1",
                            "disposition": "moved",
                            "history_row": {
                                "subject": "INV-1",
                                "disposition": "moved",
                                "covers": bad_val,
                                "reason": "shifted",
                            },
                        }
                    ]
                },
                {
                    "items": [
                        {
                            "id": "INV-1",
                            "disposition": "moved",
                            "history_row": {
                                "subject": "INV-1",
                                "disposition": "moved",
                                "covers": [{"id": "RLZ-1"}],
                                "reason": "shifted",
                            },
                        }
                    ]
                },
            ]
        )
        cl_cov = BatchModelClient(backend=be_cov, system_prompt="sys")
        inp_cov = Stage2Inputs(cfg, _make_stage0(), {}, cl_cov, HandoffDraft(), ProvenanceLedger())

        def _val_cov(_it: Mapping[str, Any], a: Mapping[str, Any]) -> str | None:
            return stage2_knowledge.validate_invariant_reply(
                a, ("stmt", {}, ["RLZ-1"]), check_quotes=False, owned_entry_ids=frozenset({"RLZ-1"})
            )

        res_cov = exec_stage2_batch(inp_cov, "invariants", [{"id": "INV-1"}], pctx, (_val_cov,))
        assert len(res_cov) == 1 and cl_cov.telemetry.item_reasks == 1
        assert "invalid_covers_shape" in be_cov.requests[1].user_prompt
        assert "covers" in be_cov.requests[1].user_prompt

        # 2) withdraw_entry_ids malformed twice -> fails closed as LLM_SCHEMA_INVALID naming item & field.
        bad_w_reply = {
            "items": [
                {
                    "id": "INV-1",
                    "disposition": "extended",
                    "withdraw_entry_ids": bad_val,
                    "history_row": {
                        "subject": "INV-1",
                        "disposition": "extended",
                        "reason": "retained",
                    },
                }
            ]
        }
        be_w = _ScriptedBackend(replies=[bad_w_reply, bad_w_reply])
        cl_w = BatchModelClient(backend=be_w, system_prompt="sys")
        inp_w = Stage2Inputs(cfg, _make_stage0(), {}, cl_w, HandoffDraft(), ProvenanceLedger())

        def _val_w(_it: Mapping[str, Any], a: Mapping[str, Any]) -> str | None:
            return stage2_knowledge.validate_invariant_reply(
                a,
                ("stmt", {}, []),
                check_quotes=False,
                existing_handoff_handles=frozenset({"s2-0001"}),
            )

        with pytest.raises(HarnessAbort) as ab_w:
            exec_stage2_batch(inp_w, "invariants", [{"id": "INV-1"}], pctx, (_val_w,))
        assert ab_w.value.stop_reason is StopReason.LLM_SCHEMA_INVALID
        assert "INV-1" in ab_w.value.detail
        assert "invalid_withdraw_entry_ids" in ab_w.value.detail
        assert "withdraw_entry_ids" in ab_w.value.detail

        # 3) admission.criteria malformed on author -> single-item re-ask surfaces exact field -> valid passes.
        good_ent = {
            "id": "e1",
            "title": "New rule",
            "statement": "Enforces invariant.",
            "scope": {"applicability": "all", "conditions": ["always"], "exclusions": ["none"]},
            "admission": {"criteria": ["spans_locations"], "justification": "Spans modules."},
            "target": [{"path": "src/a.py", "locator": {"kind": "file"}, "rationale": "Owns it."}],
            "proofs": [],
        }
        bad_ent = {**good_ent, "admission": {"criteria": bad_val, "justification": "Bad."}}
        be_adm = _ScriptedBackend(
            replies=[
                {"items": [{"id": "hunk:1", "decision": "author", "entries": [bad_ent]}]},
                {"items": [{"id": "hunk:1", "decision": "author", "entries": [good_ent]}]},
            ]
        )
        cl_adm = BatchModelClient(backend=be_adm, system_prompt="sys")
        inp_adm = Stage2Inputs(cfg, _make_stage0(), {}, cl_adm, HandoffDraft(), ProvenanceLedger())

        def _val_adm(it: Mapping[str, Any], a: Mapping[str, Any]) -> str | None:
            return stage2_knowledge._validate_unexplained(it, a, frozenset())

        res_adm = exec_stage2_batch(inp_adm, "unexplained", [{"id": "hunk:1"}], pctx, (_val_adm,))
        assert len(res_adm) == 1 and cl_adm.telemetry.item_reasks == 1
        assert "invalid_admission_criteria" in be_adm.requests[1].user_prompt
        assert "admission.criteria" in be_adm.requests[1].user_prompt


def test_stage2a_entry_shapes_use_read_handoff_shapes_and_proof_validation() -> None:
    """Verify Stage-2A prompt parity, bare-string proof & missing-rationale re-ask, and read_handoff_shapes."""
    prompt = build_stage2a_knowledge_prompt(
        "unexplained_hunks",
        [{"id": "hunk:sha256:abc"}],
        StagePromptContext(leaf_id="261210-GCP-L3", task_doc_ref="t/03.json"),
    )
    assert '"proofs":[{"test":' in prompt
    assert '"facet":' in prompt
    assert '"rationale":' in prompt

    # Bare-string proofs failure on authored entry.
    r1_bad_proofs = {
        "id": "ent-l81-detached-seat-settle",
        "title": "Create-mode launch may confirm a settled detached external seat server",
        "statement": "Create mode confirms an exact-1 settled detached seat outside roots.",
        "scope": {
            "applicability": "Role launch binding confirmation.",
            "conditions": ["execution mode is create"],
            "exclusions": ["legacy open-held"],
        },
        "admission": {
            "criteria": ["spans_locations", "guarded_by_test"],
            "justification": "Spans code and docs and is proven by tests.",
        },
        "target": [
            {
                "path": "mcp/src/agents_remember/cli/role_launch_confirmation.py",
                "locator": {"kind": "symbol", "name": "_evaluate_external_spawner"},
                "rationale": "Computes the detached fallback verdict.",
            }
        ],
        "proofs": [
            "mcp/tests/test_launch_seat_server_records.py::TestDetachedExternalSpawnerConfirmation::test_detached_external_fallback_confirms_after_settle_window"
        ],
    }
    err_proofs = _entry_err(r1_bad_proofs, "hunk:sha256:abc", new_rule=True)
    assert err_proofs is not None
    assert "a proof is {test, facet}" in err_proofs

    # Missing realization_rationale and per-target rationale is rejected in Stage 2A.
    no_rationale = {
        **r1_bad_proofs,
        "target": [
            {
                "path": "mcp/src/agents_remember/cli/role_launch_confirmation.py",
                "locator": {"kind": "symbol", "name": "_evaluate_external_spawner"},
            }
        ],
        "proofs": [
            {
                "test": "mcp/tests/test_launch_seat_server_records.py::test_detached_external_fallback_confirms_after_settle_window",
                "facet": "Confirms settled detached external seat server in create mode.",
            }
        ],
    }
    err_rat = _entry_err(no_rationale, "hunk:sha256:abc", new_rule=True)
    assert err_rat is not None
    assert "rationale" in err_rat.lower()

    # Valid authored entry with {test, facet} proofs and target rationale passes cleanly.
    valid_author = {
        **r1_bad_proofs,
        "proofs": [
            {
                "test": "mcp/tests/test_launch_seat_server_records.py::TestDetachedExternalSpawnerConfirmation::test_detached_external_fallback_confirms_after_settle_window",
                "facet": "Confirms settled detached external seat server in create mode.",
            }
        ],
    }
    assert _entry_err(valid_author, "hunk:sha256:abc", new_rule=True) is None

    # Title > 80 chars and multiline title rejected via AR read_title.
    long_title = {**valid_author, "title": "x" * 81}
    assert _entry_err(long_title, "hunk:sha256:abc", new_rule=True) is not None
    multi_title = {**valid_author, "title": "Line one\nLine two"}
    assert _entry_err(multi_title, "hunk:sha256:abc", new_rule=True) is not None

    # Single entry without admission/target/invariant_id gives
    # 0 problems on read_handoff_shapes vs >=1 admission/attachment problem on read_handoff.
    single_entry = {
        "id": "ent-single-ruling",
        "statement": "Unattached ruling entry checked in isolation.",
    }
    _, shape_probs = ar_handoff.read_handoff_shapes({"entries": [single_entry]})
    _, full_probs = ar_handoff.read_handoff({"entries": [single_entry]})
    assert shape_probs == []
    assert len(full_probs) >= 1

    # Extended invariant entry carrying bare-string proofs is ALSO caught by Stage 2A.
    inv_err = stage2_knowledge.validate_invariant_reply(
        {
            "id": "INV-BT54AJ",
            "disposition": "extended",
            "diff_quote": "def _evaluate_external_spawner(): pass",
            "record_quote": "attached-only confirmation holds",
            "entries": [
                {
                    "id": "ent-ext-1",
                    "invariant_id": "INV-BT54AJ",
                    "keep": ["statement"],
                    "target": [
                        {
                            "path": "mcp/src/agents_remember/cli/role_launch_confirmation.py",
                            "locator": {"kind": "file"},
                            "rationale": "Adds detached fallback.",
                        }
                    ],
                    "proofs": ["mcp/tests/test_x.py::test_y"],
                }
            ],
            "history_row": {
                "subject": "INV-BT54AJ",
                "disposition": "extended",
                "reason": "Adds fallback.",
            },
        },
        (
            "attached-only confirmation holds",
            {
                "mcp/src/agents_remember/cli/role_launch_confirmation.py": "+def _evaluate_external_spawner(): pass"
            },
            [],
        ),
        check_quotes=True,
    )
    assert inv_err is not None
    assert "a proof is {test, facet}" in inv_err
    # Records omitting local `key` when `id` is set default `key` to `id` in Stage 2A validation.
    # Extended invariant with empty entries[] is rejected immediately in Stage 2A.
    empty_ext_err = stage2_knowledge.validate_invariant_reply(
        {
            "id": "INV-BT54AJ",
            "disposition": "extended",
            "diff_quote": "def _evaluate_external_spawner(): pass",
            "record_quote": "attached-only confirmation holds",
            "entries": [],
            "history_row": {"subject": "INV-BT54AJ", "disposition": "extended", "reason": "r"},
        },
        (
            "attached-only confirmation holds",
            {"src/a.py": "+def _evaluate_external_spawner(): pass"},
            [],
        ),
        check_quotes=True,
    )
    assert empty_ext_err is not None and "extended_requires_added_entry" in empty_ext_err
    assert stage2_closure.sanitize_keep_row(
        {
            "id": "INV-NO-TITLE",
            "kind": "invariant",
            "fields": {"statement": "s"},
            "keep": ["title", "applicability"],
        },
        {"statement": "old", "applicability": "a", "conditions": ["c"], "exclusions": ["e"]},
    )["keep"] == ["applicability", "conditions", "exclusions"]
    assert any(
        "fields has history keys" in e
        for e in stage2_dtos.validate_patch_pre(
            {
                "upsert_records": [
                    {"id": "INV-1", "key": "INV-1", "kind": "invariant", "fields": {"covers": []}}
                ]
            }
        )
    )
    keyless_rec_err = stage2_knowledge.validate_invariant_reply(
        {
            "id": "INV-BT54AJ",
            "disposition": "changed",
            "diff_quote": "def _evaluate_external_spawner(): pass",
            "record_quote": "attached-only confirmation holds",
            "entries": [],
            "records": [
                {
                    "id": "INV-BT54AJ",
                    "kind": "invariant",
                    "fields": {"statement": "Updated invariant statement."},
                    "keep": ["applicability", "conditions", "exclusions", "title"],
                }
            ],
            "history_row": {
                "subject": "INV-BT54AJ",
                "disposition": "changed",
                "effect": "clarify",
                "reason": "Updated statement.",
            },
        },
        (
            "attached-only confirmation holds",
            {
                "mcp/src/agents_remember/cli/role_launch_confirmation.py": "+def _evaluate_external_spawner(): pass"
            },
            [],
        ),
        check_quotes=True,
    )
    assert keyless_rec_err is None
    # Extended disposition forbids mutating stored statement/record (keeps K_B revision unchanged).
    ext_stmt_err = stage2_knowledge.validate_invariant_reply(
        {
            "id": "INV-BT54AJ",
            "disposition": "extended",
            "diff_quote": "def _evaluate_external_spawner(): pass",
            "record_quote": "attached-only confirmation holds",
            "entries": [
                {
                    "id": "ent-ext-stmt",
                    "invariant_id": "INV-BT54AJ",
                    "statement": "Rewritten summary statement that differs from stored.",
                    "target": [
                        {
                            "path": "mcp/src/agents_remember/cli/role_launch_confirmation.py",
                            "locator": {"kind": "file"},
                            "rationale": "Adds detached fallback.",
                        }
                    ],
                }
            ],
            "history_row": {
                "subject": "INV-BT54AJ",
                "disposition": "extended",
                "reason": "Adds realization.",
            },
        },
        (
            "attached-only confirmation holds",
            {
                "mcp/src/agents_remember/cli/role_launch_confirmation.py": "+def _evaluate_external_spawner(): pass"
            },
            [],
        ),
        check_quotes=True,
    )
    assert ext_stmt_err is not None and "extended_forbids_statement_edit" in ext_stmt_err
    # Touched/stale required_cover_ids MUST appear in history_row.covers during Stage 2A validation.
    miss_cov_err = stage2_knowledge.validate_invariant_reply(
        {
            "id": "INV-BT54AJ",
            "disposition": "moved",
            "entries": [],
            "records": [],
            "history_row": {
                "subject": "INV-BT54AJ",
                "disposition": "moved",
                "covers": [],
                "reason": "Moved without covering touched realization.",
            },
        },
        ("attached-only confirmation holds", {}, ["RLZ-TOUCHED1"]),
        check_quotes=True,
        owned_entry_ids=frozenset({"RLZ-TOUCHED1"}),
    )
    assert miss_cov_err is not None and "missing_required_covers" in miss_cov_err
    ok_cov_err = stage2_knowledge.validate_invariant_reply(
        {
            "id": "INV-BT54AJ",
            "disposition": "moved",
            "entries": [],
            "records": [],
            "history_row": {
                "subject": "INV-BT54AJ",
                "disposition": "moved",
                "covers": [{"id": "RLZ-TOUCHED1"}],
                "reason": "Re-anchors touched realization.",
            },
        },
        ("attached-only confirmation holds", {}, ["RLZ-TOUCHED1"]),
        check_quotes=True,
        owned_entry_ids=frozenset({"RLZ-TOUCHED1"}),
    )
    assert ok_cov_err is None


def test_validators_collect_all_errors_without_short_circuiting() -> None:
    """Effect, quote, and entry-shape errors all surface together in one validate_item call."""
    pctx = StagePromptContext(leaf_id="L3", task_doc_ref="t/leaf.json")
    for kind in ("invariants", "same_file"):
        prompt = build_stage2a_knowledge_prompt(kind, [{"id": "INV-BT54AJ"}], pctx)
        assert '"target":[' in prompt
        assert '"rationale":' in prompt
        assert '"proofs":[{"test":' in prompt

    # Combined bad effect, ungrounded quote, and missing target rationale
    # MUST ALL appear in one combined error string so single-item re-ask sees every defect!
    multi_err = stage2_knowledge.validate_invariant_reply(
        {
            "id": "INV-BT54AJ",
            "disposition": "changed",
            "diff_quote": "not in diff",
            "record_quote": "not in record",
            "history_row": {
                "subject": "INV-BT54AJ",
                "disposition": "changed",
                "effect": "bogus_effect",
                "reason": "Claimed.",
            },
            "entries": [
                {
                    "id": "bt54aj-detached-external-fallback",
                    "invariant_id": "INV-BT54AJ",
                    "keep": ["statement"],
                    "target": [
                        {
                            "path": "mcp/src/agents_remember/cli/role_launch_confirmation.py",
                            "locator": {"kind": "symbol", "name": "_evaluate_external_spawner"},
                        }
                    ],
                }
            ],
        },
        (
            "stored invariant text",
            {"mcp/src/agents_remember/cli/role_launch_confirmation.py": "+def f(): pass"},
            [],
        ),
        check_quotes=True,
    )
    assert multi_err is not None
    assert "missing_effect" in multi_err
    assert "ungrounded_quotes" in multi_err
    assert "missing_rationale" in multi_err

    # Foreign covers ID and dangling handoff cover on moved/no_impact are caught at validation.
    cov_err = stage2_knowledge.validate_invariant_reply(
        {
            "id": "INV-BT54AJ",
            "disposition": "moved",
            "history_row": {
                "subject": "INV-BT54AJ",
                "disposition": "moved",
                "covers": [{"id": "RLZ-FOREIGN"}, {"handoff": "e1"}],
                "reason": "Shifted.",
            },
        },
        ("stored invariant text", {}, []),
        check_quotes=True,
        owned_entry_ids=frozenset({"RLZ-OWNED"}),
    )
    assert cov_err is not None
    assert "foreign_cover_id" in cov_err
    assert "dangling_handoff_cover" in cov_err

    # Sibling dependent validator collects both RecordRow effect error and stands_on_patch error.
    dep_err = stage2_relations._validate_dependent_reply(
        {
            "id": "DPD-1",
            "document_edited": True,
            "existing_stands_on": [{"kind": "file", "path": "a.py"}],
        },
        {
            "action": "confirm",
            "record": {
                "key": "DPD-1",
                "kind": "dependent",
                "id": "DPD-1",
                "fields": {
                    "stands_on_patch": {
                        "keep_unchanged": True,
                        "add": [{"kind": "file", "path": "a.py"}],
                    }
                },
            },
            "history_row": {"subject": "DPD-1", "disposition": "no_impact"},
        },
    )
    assert dep_err is not None
    assert "dependent_confirm_requires_changed" in dep_err
    assert "duplicate_stands_on_add" in dep_err

    # Malformed nested values (int 1, dict {}, str) produce typed ValidationProblems without TypeError.
    for bad in (1, {}, "guarded_by_test"):
        bad_entry = {
            "id": "e1",
            "title": "Rule",
            "statement": "Enforces rule.",
            "scope": {"applicability": "all", "conditions": ["c"], "exclusions": ["e"]},
            "admission": {"criteria": bad, "justification": "j"},
            "target": [{"path": "src/a.py", "locator": {"kind": "file"}, "rationale": "r"}],
            "proofs": [],
        }
        adm_probs = stage2_dtos.validate_entry_problems(
            bad_entry, subject="hunk:mal", new_rule=True, index=2
        )
        hit_adm = [p for p in adm_probs if p.code == "invalid_admission_criteria"]
        assert len(hit_adm) == 1
        assert hit_adm[0].where_field == "admission.criteria"
        assert hit_adm[0].target_id == "hunk:mal" and hit_adm[0].where_index == 2

    for bad in (1, {}):
        cov_bag = stage2_dtos.ProblemBag("INV-MAL", "history")
        stage2_closure.check_required_covers(cov_bag, {"covers": bad}, ["RLZ-1"])
        assert [p.code for p in cov_bag.items] == ["invalid_covers_shape"]
        assert cov_bag.items[0].where_field == "covers"
        assert not stage2_closure.has_retained_handoff_entry(
            frozenset({"s2-0001"}), {"withdraw_entry_ids": bad}
        )
        inv_mal_err = stage2_knowledge.validate_invariant_reply(
            {
                "id": "INV-MAL",
                "disposition": "extended",
                "withdraw_entry_ids": bad,
                "history_row": {
                    "subject": "INV-MAL",
                    "disposition": "extended",
                    "covers": bad,
                    "reason": "r",
                },
            },
            ("stmt", {}, ["RLZ-1"]),
            check_quotes=False,
            owned_entry_ids=frozenset({"RLZ-1"}),
            existing_handoff_handles=frozenset({"s2-0001"}),
        )
        assert inv_mal_err is not None
        assert "invalid_covers_shape" in inv_mal_err
        assert "invalid_withdraw_entry_ids" in inv_mal_err
        patch_cov_errs = stage2_dtos.validate_patch_pre(
            {
                "upsert_history": [
                    {
                        "subject": "INV-MAL",
                        "disposition": "moved",
                        "covers": bad,
                        "reason": "r",
                    }
                ]
            }
        )
        assert any("invalid_covers_shape" in e for e in patch_cov_errs)
    _assert_attach_malformed_covers_and_retry(pctx)


def _assert_attach_malformed_covers_and_retry(pctx: StagePromptContext) -> None:
    """Attach reply carrying scalar/falsy covers returns field-specific error (0 TypeError)."""
    valid_attach_entry = {
        "id": "e1",
        "invariant_id": "INV-1",
        "keep": ["statement"],
        "target": [{"path": "src/a.py", "locator": {"kind": "file"}, "rationale": "r"}],
    }
    unexp_item = {"id": "hunk:sha256:attach1"}
    for bad_cov in (1, 0, "", {}):
        attach_err = stage2_knowledge._validate_unexplained(
            unexp_item,
            {
                "id": "hunk:sha256:attach1",
                "decision": "attach",
                "entries": [valid_attach_entry],
                "records": [],
                "history_rows": [
                    {
                        "subject": "INV-1",
                        "disposition": "extended",
                        "reason": "r",
                        "covers": bad_cov,
                    }
                ],
            },
            frozenset({"INV-1"}),
        )
        assert attach_err is not None
        assert "covers" in attach_err and "list" in attach_err
    ok_attach = {
        "id": "hunk:sha256:attach1",
        "decision": "attach",
        "entries": [valid_attach_entry],
        "records": [],
        "history_rows": [
            {
                "subject": "INV-1",
                "disposition": "extended",
                "reason": "r",
                "covers": [{"handoff": "e1"}],
            }
        ],
    }
    assert (
        stage2_knowledge._validate_unexplained(unexp_item, ok_attach, frozenset({"INV-1"})) is None
    )
    bad_attach = {
        **ok_attach,
        "history_rows": [
            {"subject": "INV-1", "disposition": "extended", "reason": "r", "covers": 1}
        ],
    }
    be_att = _ScriptedBackend(replies=[{"items": [bad_attach]}, {"items": [ok_attach]}])
    cl_att = BatchModelClient(backend=be_att, system_prompt="sys")
    with tempfile.TemporaryDirectory() as raw_att:
        inp_att = Stage2Inputs(
            _make_cfg(Path(raw_att)),
            _make_stage0(),
            {},
            cl_att,
            HandoffDraft(),
            ProvenanceLedger(),
        )
        res_att = exec_stage2_batch(
            inp_att,
            "unexplained",
            [unexp_item],
            pctx,
            (
                lambda it, ans: stage2_knowledge._validate_unexplained(
                    it, ans, frozenset({"INV-1"})
                ),
            ),
        )
    assert len(be_att.requests) == 2 and cl_att.telemetry.item_reasks == 1
    assert "covers" in be_att.requests[1].user_prompt
    assert res_att[0][1]["history_rows"][0]["covers"] == [{"handoff": "e1"}]


def test_leaf_dispositions_exclude_consolidation_dispositions() -> None:
    """Subtraction identity against AR CONSOLIDATION_DISPOSITIONS and rejection of stands/unresolved on leaf items."""
    assert set(LEAF_FAMILY_DISPOSITIONS) == set(FAMILY_DISPOSITIONS) - set(
        CONSOLIDATION_DISPOSITIONS
    )
    assert set(LEAF_INVARIANT_DISPOSITIONS) == set(INVARIANT_DISPOSITIONS) - set(
        CONSOLIDATION_DISPOSITIONS
    )
    assert frozenset(LEAF_INVARIANT_DISPOSITIONS) == stage2_knowledge.VALID_INVARIANT_DISPOSITIONS

    fam_item = {"id": "FAM-0TR1G5", "family": {"id": "FAM-0TR1G5", "members": ["INV-47NR7E"]}}
    for bad_disp in CONSOLIDATION_DISPOSITIONS:
        fam_err = stage2_relations._validate_family_reply(
            fam_item,
            {
                "disposition": bad_disp,
                "history_row": {
                    "subject": "FAM-0TR1G5",
                    "disposition": bad_disp,
                    "examined": ["INV-47NR7E"],
                    "reason": "Wrong consolidation disposition on leaf.",
                },
            },
        )
        assert fam_err is not None and bad_disp in fam_err
        inv_err = stage2_knowledge.validate_invariant_reply(
            {"id": "INV-47NR7E", "disposition": bad_disp},
            ("text", {}, []),
            check_quotes=True,
        )
        assert inv_err is not None and bad_disp in inv_err

    assert (
        stage2_relations._validate_family_reply(
            fam_item,
            {
                "disposition": "no_impact",
                "history_row": {
                    "subject": "FAM-0TR1G5",
                    "disposition": "no_impact",
                    "examined": ["INV-47NR7E"],
                    "reason": "Unchanged on leaf.",
                },
            },
        )
        is None
    )


def test_unexplained_hunk_and_family_effect_hygiene(tmp_path: Path) -> None:
    """Verify unexplained hunk:* validation hygiene and family non-changed effect stripping."""
    cfg = _make_cfg(tmp_path)
    pctx = StagePromptContext(leaf_id="261210-GCP-L3", task_doc_ref="t/03.json")
    assert stage2_knowledge._validate_unexplained(
        {"id": "hunk:sha256:abc"},
        {
            "decision": "author",
            "history_rows": [{"subject": "hunk:sha256:abc", "disposition": "assigned"}],
        },
        frozenset(),
    )
    attach_ans = {
        "id": "hunk:sha256:abc",
        "decision": "attach",
        "diff_quote": "+def enforce_inv_one():",
        "record_quote": "Invariant one always holds.",
        "entries": [
            {
                "id": "e1",
                "invariant_id": "INV-1",
                "keep": ["statement"],
                "target": [
                    {
                        "path": "src/a.py",
                        "locator": {"kind": "file"},
                        "rationale": "Enforces INV-1.",
                    }
                ],
            }
        ],
        "history_rows": [{"subject": "hunk:sha256:abc", "disposition": "assigned"}],
    }
    assert (
        stage2_knowledge._validate_unexplained({"id": "hunk:sha256:abc"}, attach_ans, frozenset())
        is None
    )
    u_draft, u_prov = HandoffDraft(), ProvenanceLedger()
    u_bundle = {
        "invariantCatalog": {"INV-1": {"id": "INV-1", "statement": "Invariant one always holds."}},
        "unexplainedHunks": [
            {
                "rowSubject": "hunk:sha256:abc",
                "path": "src/a.py",
                "diffText": "@@ -1 +1 @@\n+def enforce_inv_one():\n",
            }
        ],
    }
    u_client = BatchModelClient(
        backend=_ScriptedBackend([{"items": [attach_ans]}]), system_prompt="sys"
    )
    stage2_knowledge._run_unexplained(
        Stage2Inputs(cfg, _make_stage0(bundle=u_bundle), u_bundle, u_client, u_draft, u_prov),
        Stage2Result(),
        pctx,
        stage2_dtos.LocalHandleAllocator(run_tag="s2a"),
    )
    assert u_draft.history == []
    assert any(a["kind"] == "drop_stray_attach_hunk_row" for a in u_prov.deterministic_alignments)

    # New invariant entry claiming guarded_by_test without proofs[] is refused in Stage 2A.
    no_proof_new = {
        "id": "e1",
        "title": "New guarded rule",
        "statement": "Enforces bound.",
        "scope": {"applicability": "all", "conditions": ["always"], "exclusions": ["none"]},
        "admission": {"criteria": ["spans_locations", "guarded_by_test"], "justification": "Test."},
        "target": [{"path": "src/a.py", "locator": {"kind": "file"}, "rationale": "Owns it."}],
        "proofs": [],
    }
    probs_gbt = stage2_dtos.validate_entry_problems(no_proof_new, subject="hunk:1", new_rule=True)
    assert any(p.code == "guarded_by_test_requires_proof" for p in probs_gbt)
    assert (
        stage2_dtos.validate_entry_problems(
            {
                **no_proof_new,
                "admission": {"criteria": ["spans_locations"], "justification": "Ok."},
            },
            subject="hunk:1",
            new_rule=True,
        )
        == []
    )
    assert (
        stage2_dtos.validate_entry_problems(
            {**no_proof_new, "proofs": [{"test": "tests/t.py::test_a", "facet": "guards bound"}]},
            subject="hunk:1",
            new_rule=True,
        )
        == []
    )

    # Family changed without valid effect triggers re-ask; non-changed effect is stripped + logged.
    assert stage2_relations._validate_family_reply(
        {"id": "FAM-1"},
        {"disposition": "changed", "history_row": {"subject": "FAM-1", "disposition": "changed"}},
    )
    fam_backend = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": "FAM-1",
                        "disposition": "no_impact",
                        "history_row": {
                            "subject": "FAM-1",
                            "disposition": "no_impact",
                            "effect": "clarify",
                            "reason": "unchanged",
                        },
                    }
                ]
            }
        ]
    )
    f_draft, f_prov = HandoffDraft(), ProvenanceLedger()
    f_bundle = {"familyCatalog": {"FAM-1": {"id": "FAM-1", "status": "accepted"}}}
    run_stage2b(
        Stage2Inputs(
            cfg,
            _make_stage0(bundle=f_bundle),
            f_bundle,
            BatchModelClient(backend=fam_backend, system_prompt="sys"),
            f_draft,
            f_prov,
        ),
        Stage2Result(),
        pctx,
        exec_stage2_batch,
    )
    assert "effect" not in f_draft.history[0]
    assert any(
        a["kind"] == "strip_family_non_changed_effect" for a in f_prov.deterministic_alignments
    )

    # Prompt/validator alignment: unique 2-entry handles, keep restricted to invariant/family,
    # and extended allows retained existing handoff sibling without adding a new entry.
    unexp_prompt = build_stage2a_knowledge_prompt("unexplained", [{"id": "hunk:2ent"}], pctx)
    assert '"id":"e1", "invariant_id"' not in unexp_prompt
    assert 'unique local handle `"id"`' in unexp_prompt
    assert '"e1", `"e2"`' in unexp_prompt or '"e1"`, `"e2"' in unexp_prompt
    two_entries = [
        {
            "id": "e1",
            "invariant_id": "INV-1",
            "keep": ["statement"],
            "target": [{"path": "src/a.py", "locator": {"kind": "file"}, "rationale": "First."}],
        },
        {
            "id": "e2",
            "invariant_id": "INV-2",
            "keep": ["statement"],
            "target": [{"path": "src/a.py", "locator": {"kind": "file"}, "rationale": "Second."}],
        },
    ]
    assert (
        stage2_knowledge._validate_unexplained(
            {"id": "hunk:2ent"},
            {"decision": "attach", "entries": two_entries},
            frozenset({"INV-1", "INV-2"}),
        )
        is None
    )
    be_2, _, _, _ = stage2_dtos.LocalHandleAllocator(run_tag="s2a").bind_item_handles(
        "hunk:2ent", two_entries, [], []
    )
    assert len({e["id"] for e in be_2}) == 2
    with pytest.raises(ValueError, match="duplicate raw entry id"):
        stage2_dtos.LocalHandleAllocator(run_tag="s2a").bind_item_handles(
            "hunk:dup", [two_entries[0], {**two_entries[1], "id": "e1"}], [], []
        )

    rep_prompt = build_stage3_repair_prompt(
        stage_label="MQC", round_num=1, payload={"problems": [], "affected": {}, "context": {}}
    )
    assert "ONLY on `kind:'invariant'` and `kind:'family'` updates" in rep_prompt
    assert "NEVER on `dependent`/`decision`/`weakness`" in rep_prompt
    for bad_kind, bad_id in (("dependent", "DPD-1"), ("decision", "DEC-1"), ("weakness", "WKN-1")):
        k_errs = stage2_dtos.validate_patch_pre(
            {
                "upsert_records": [
                    {
                        "id": bad_id,
                        "key": bad_id,
                        "kind": bad_kind,
                        "fields": {},
                        "keep": ["statement"],
                    }
                ]
            }
        )
        assert any("supported only on 'invariant' and 'family'" in e for e in k_errs), k_errs

    inv_prompt = build_stage2a_knowledge_prompt("invariants", [{"id": "INV-1"}], pctx)
    retained_clause = (
        "unless an existing handoff entry for this subject is already retained in the draft"
    )
    assert retained_clause in inv_prompt
    assert retained_clause in rep_prompt
    ret_reply = {
        "id": "INV-1",
        "disposition": "extended",
        "diff_quote": "def keep_sibling(): pass",
        "record_quote": "Invariant statement holds.",
        "entries": [],
        "history_row": {"subject": "INV-1", "disposition": "extended", "reason": "Retain sibling."},
    }
    ev_ret = ("Invariant statement holds.", {"src/a.py": "+def keep_sibling(): pass\n"}, [])
    assert (
        stage2_knowledge.validate_invariant_reply(
            ret_reply,
            ev_ret,
            check_quotes=True,
            existing_handoff_handles=frozenset({"s2-0001"}),
        )
        is None
    )
    withdrawn_err = stage2_knowledge.validate_invariant_reply(
        {**ret_reply, "withdraw_entry_ids": ["s2-0001"]},
        ev_ret,
        check_quotes=True,
        existing_handoff_handles=frozenset({"s2-0001"}),
    )
    assert withdrawn_err is not None and "extended_requires_added_entry" in withdrawn_err
    assert compact_json(two_entries)  # ensures compact_json stays exercised


def test_entry_keep_note_parity_hint_and_real_attach_dry_run(tmp_path: Path) -> None:
    """Shared ENTRY_KEEP_NOTE across all 3 Stage-2A branches, AR decoder check, and real writer dry-run."""
    ctx = StagePromptContext(leaf_id="261130-FEA-L5", task_doc_ref="task.json")
    for kind in ("invariants", "same_file", "unexplained"):
        prompt = build_stage2a_knowledge_prompt(kind, [{"id": "item-1"}], ctx)
        assert ENTRY_KEEP_NOTE in prompt

    # AR decoder rejects missing statement/keep and contradictory statement+keep.
    raw_attach = {
        "id": "attach-1",
        "invariant_id": "INV-4JD2MT",
        "target": [
            {
                "path": "src/app.py",
                "locator": {"kind": "file"},
                "rationale": "Enforces rendering order.",
            }
        ],
    }
    err = _entry_err(raw_attach, "hunk:sha256:abc", new_rule=False)
    assert err is not None
    assert "producer's verbatim text" in err

    contradictory = {**raw_attach, "statement": "New wording.", "keep": ["statement"]}
    contra_err = stage2_knowledge._validate_unexplained(
        {"id": "hunk:sha256:abc"},
        {"decision": "attach", "entries": [contradictory]},
        frozenset({"INV-4JD2MT"}),
    )
    assert contra_err is not None and "entry_keep_scope_invalid" in contra_err

    # Deterministic keep:['statement'] normalization logs provenance and passes validator + real writer.
    prov = ProvenanceLedger()
    norm_attach = stage2_knowledge._norm_keep(raw_attach, "hunk:sha256:abc", prov)
    assert norm_attach["keep"] == ["statement"]
    assert any(a["kind"] == "inject_keep_statement" for a in prov.deterministic_alignments)
    assert (
        stage2_knowledge._validate_unexplained(
            {"id": "hunk:sha256:abc"},
            {"decision": "attach", "entries": [norm_attach]},
            frozenset({"INV-4JD2MT"}),
        )
        is None
    )

    # Real leaf_write_report(commit=False) dry-run on normalized unexplained attach -> 0 problems!
    code, mem, code_base, mem_base = _real_bundle_fixture(tmp_path)
    (code / "pkg" / "gate.py").write_text(
        "def check_gate(x):\n    return x >= 1\n\n\ndef extra_note():\n    return 'ok'\n",
        encoding="utf-8",
    )
    coord = tmp_path / "coord"
    task_root = coord / "tasks" / "agents-remember" / "261210_guided-curation-pipeline"
    encl = task_root / "enclosures" / "261210-gcp-l3"
    encl.mkdir(parents=True)
    (task_root / "task.md").write_text("# Task\n", encoding="utf-8")
    contract_path = encl / "series-contract.md"
    contract_path.write_text(
        "---\n"
        "schema: ar-series-contract/v1\n"
        "schemaVersion: 1.0\n"
        "kind: leaf\n"
        "task_id: 261210_GUIDED-CURATION-PIPELINE\n"
        "task_name: 261210_guided-curation-pipeline\n"
        "repo_name: agents-remember\n"
        "workflow_kind: light-task\n"
        "memory_mode: external\n"
        "coordination:\n"
        f"  root: {coord}\n"
        f"  task_root: {task_root}\n"
        f"  series_contract_path: {contract_path}\n"
        f"  task_artifact: {task_root / 'task.md'}\n"
        f"  worktree_group: {tmp_path}\n"
        "  leaf_id: 261210-GCP-L3\n"
        "code:\n"
        f"  repo_path: {code}\n"
        "  source_branch: main\n"
        "  work_branch: main\n"
        f"  base_commit: {code_base}\n"
        f"  worktree: {code}\n"
        "lifecycle:\n"
        "  id: lifecycle-fixture\n"
        "memory:\n"
        "  mode: external\n"
        f"  repo_path: {mem}\n"
        "  source_branch: main\n"
        "  work_branch: main\n"
        f"  base_commit: {mem_base}\n"
        f"  worktree: {mem}\n"
        f"  ledger: {mem / 'memory.md'}\n"
        "human_review:\n"
        "  status: pending-review\n"
        "  approved_for_commit: no\n"
        "closeout:\n"
        "  status: not-started\n"
        "---\n",
        encoding="utf-8",
    )
    contract = load_contract(contract_path)
    attach_norm = stage2_knowledge._norm_keep(
        {
            "id": "attach-1",
            "invariant_id": "INV-AAAAAA",
            "target": [
                {
                    "path": "pkg/gate.py",
                    "locator": {"kind": "symbol", "name": "extra_note"},
                    "rationale": "Companion helper under same gate contract.",
                }
            ],
        },
        "hunk:sha256:abc",
        prov,
    )
    report = leaf_write_report(
        contract,
        WriteSubmission(
            document={
                "entries": [attach_norm],
                "records": [],
                "history": [
                    {
                        "subject": "INV-AAAAAA",
                        "disposition": "extended",
                        "covers": [{"handoff": "attach-1"}],
                        "reason": "Attached realization keeps statement unchanged.",
                    }
                ],
            },
            handoff_path="handoff.json",
            authorization_ref="261210-GCP-L3",
            commit=False,
        ),
    )
    assert not isinstance(report, str)
    doc = report.to_document()
    assert doc["state"] == "planned", doc
    assert doc.get("problems") == [], f"writer problems: {doc.get('problems')}"
    blocking_violations = [v for v in (doc.get("violations") or []) if not v.get("reportOnly")]
    assert blocking_violations == [], f"blocking violations: {blocking_violations}"


def test_unexplained_prompt_criteria_and_attach_quote_downgrade(tmp_path: Path) -> None:
    """All 3 unexplained criteria and deterministic quote-grounding downgrade on attach."""
    inv_id = "INV-Z3JA5H"
    inv_stmt = "A successful leaf landing asks for at most one prewarm and never depends on it."
    hunk_import = "hunk:sha256:" + ("1" * 64)
    hunk_doc = "hunk:sha256:" + ("2" * 64)
    hunk_real = "hunk:sha256:" + ("3" * 64)

    # 1. Prompt parity: all three discriminating criteria + quote fields present.
    pctx = StagePromptContext(
        leaf_id="261125-DEP-L15",
        task_doc_ref="t/15.json",
        invariant_briefs=[{"id": inv_id, "title": "Prewarm decoupling", "statement": inv_stmt}],
    )
    prompt = build_stage2a_knowledge_prompt(
        "unexplained_hunks",
        [{"id": hunk_import, "hunk": {"path": "mcp/src/worktree_tools.py"}}],
        pctx,
    )
    assert "`no_invariant` (DEFAULT)" in prompt
    assert "`attach`" in prompt
    assert "`author`" in prompt
    assert '"diff_quote":' in prompt
    assert '"record_quote":' in prompt
    assert inv_stmt in prompt

    # 2. Run _run_unexplained with 3 attaches:
    #    - 1-line import without quotes -> deterministic downgrade to no_invariant (NO re-ask!)
    #    - line-1 docstring with mismatched record_quote -> deterministic downgrade (NO re-ask!)
    #    - genuine attach with verbatim diff_quote + record_quote -> stays attach!
    bundle = {
        "invariantCatalog": {
            inv_id: {
                "id": inv_id,
                "title": "Prewarm decoupling",
                "statement": inv_stmt,
                "status": "active",
            }
        },
        "unexplainedHunks": [
            {
                "rowSubject": hunk_import,
                "coverageState": "covered",
                "path": "mcp/src/worktree_tools.py",
                "diffText": "@@ -15,2 +15,3 @@\n+from agents_remember.application.review_prewarm import request_prewarm\n",
            },
            {
                "rowSubject": hunk_doc,
                "coverageState": "covered",
                "path": "mcp/src/reviewed_content.py",
                "diffText": '@@ -1,1 +1,1 @@\n+"""Reviewed content helper module."""\n',
            },
            {
                "rowSubject": hunk_real,
                "coverageState": "covered",
                "path": "mcp/src/review_prewarm.py",
                "diffText": "@@ -40,2 +40,4 @@\n+def schedule_decoupled_prewarm(root):\n+    return spawn_detached(root)\n",
            },
        ],
    }
    backend = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": hunk_import,
                        "decision": "attach",
                        "diff_quote": "",
                        "record_quote": "",
                        "reason": "Import wires prewarm.",
                        "entries": [
                            {
                                "id": "att-import",
                                "invariant_id": inv_id,
                                "keep": ["statement"],
                                "target": [
                                    {
                                        "path": "mcp/src/worktree_tools.py",
                                        "locator": {"kind": "line_range", "start": 18, "end": 18},
                                        "rationale": "Imports prewarm.",
                                    }
                                ],
                                "proofs": [{"test": "tests/t.py::test_a", "facet": "wires call"}],
                            }
                        ],
                        "records": [],
                        "history_rows": [],
                    },
                    {
                        "id": hunk_doc,
                        "decision": "attach",
                        "diff_quote": '"""Reviewed content helper module."""',
                        "record_quote": "completely invented quote not in invariant",
                        "reason": "Docstring mentions module.",
                        "entries": [
                            {
                                "id": "att-doc",
                                "invariant_id": inv_id,
                                "keep": ["statement"],
                                "target": [
                                    {
                                        "path": "mcp/src/reviewed_content.py",
                                        "locator": {"kind": "line_range", "start": 1, "end": 1},
                                        "rationale": "Module docstring.",
                                    }
                                ],
                                "proofs": [{"test": "tests/t.py::test_b", "facet": "doc"}],
                            }
                        ],
                        "records": [],
                        "history_rows": [],
                    },
                    {
                        "id": hunk_real,
                        "decision": "attach",
                        "diff_quote": "def schedule_decoupled_prewarm(root):",
                        "record_quote": "asks for at most one prewarm and never depends on it",
                        "reason": "New detached prewarm realization.",
                        "entries": [
                            {
                                "id": "att-real",
                                "invariant_id": inv_id,
                                "keep": ["statement"],
                                "target": [
                                    {
                                        "path": "mcp/src/review_prewarm.py",
                                        "locator": {
                                            "kind": "symbol",
                                            "name": "schedule_decoupled_prewarm",
                                        },
                                        "rationale": "Spawns detached prewarm.",
                                    }
                                ],
                                "proofs": [
                                    {"test": "tests/t.py::test_c", "facet": "detached prewarm"}
                                ],
                            }
                        ],
                        "records": [],
                        "history_rows": [],
                    },
                ]
            }
        ]
    )
    cfg = _make_cfg(tmp_path)
    client = BatchModelClient(backend=backend, system_prompt="sys")
    draft, prov, result = HandoffDraft(), ProvenanceLedger(), Stage2Result()
    stage2_knowledge._run_unexplained(
        Stage2Inputs(cfg, _make_stage0(bundle=bundle), bundle, client, draft, prov),
        result,
        pctx,
        stage2_dtos.LocalHandleAllocator(run_tag="s2a"),
    )

    # Zero re-asks (deterministic downgrade ONLY, 1 batch call).
    assert len(backend.requests) == 1
    assert client.telemetry.item_reasks == 0
    assert client.telemetry.quote_downgrades == 2
    assert client.telemetry.unexplained_attach_downgrades == 2
    assert len(result.quote_downgrades) == 2
    assert {d["subject"] for d in result.quote_downgrades} == {hunk_import, hunk_doc}
    align_kinds = [
        a for a in prov.deterministic_alignments if a.get("kind") == "downgrade_ungrounded_attach"
    ]
    assert {a["subject"] for a in align_kinds} == {hunk_import, hunk_doc}

    # Only the grounded attach survives in draft.entries; both ungrounded attaches become no_invariant!
    assert len(draft.entries) == 1
    assert draft.entries[0]["invariant_id"] == inv_id
    assert draft.entries[0]["target"][0]["path"] == "mcp/src/review_prewarm.py"
    hist_by_subj = {h["subject"]: h for h in draft.history}
    assert hist_by_subj[hunk_import]["disposition"] == "no_invariant"
    assert hist_by_subj[hunk_doc]["disposition"] == "no_invariant"
    assert hunk_real not in hist_by_subj
    _assert_stage2a_identities_ownership_and_overflow(tmp_path, cfg, client, pctx)


def _assert_stage2a_identities_ownership_and_overflow(
    tmp_path: Path, cfg: Any, client: BatchModelClient, pctx: StagePromptContext
) -> None:
    # Canonical unexplained identities (ROW_SUBJECT_PATTERN), uncovered skipped, diffText precedence,
    # multi-invariant/multi-target attachment grounding, empty ownership, and same-file locator reads.
    raw_s = _unexp.hunk_subject("src/x.py", "absent", "sha256:" + "1" * 64)
    canon_hs = "hunk:" + _unexp.hunk_item_id(raw_s)
    unexp_bundle = {
        "unexplainedHunks": [
            {
                "subject": raw_s,
                "rowSubject": canon_hs,
                "path": "src/x.py",
                "diffText": "+hunk_only_line = 1\n",
                "coverageState": "covered",
                "admits": ["no_invariant"],
            },
            {
                "subject": "file:src/uncov.py@absent",
                "rowSubject": "file:src/uncov.py@absent",
                "path": "src/uncov.py",
                "coverageState": "uncovered",
                "admits": ["onboarding_trace"],
            },
        ]
    }
    inp_u = Stage2Inputs(
        cfg,
        _make_stage0(bundle=unexp_bundle, file_diffs={"src/x.py": "+whole_file_diff\n"}),
        unexp_bundle,
        client,
        HandoffDraft(),
        ProvenanceLedger(),
    )
    collected = stage2_knowledge._collect_unexplained_items(inp_u)
    assert len(collected) == 1
    assert collected[0]["id"] == canon_hs and re.match(
        _unexp.ROW_SUBJECT_PATTERN, collected[0]["id"]
    )
    assert collected[0]["diff"] == "+hunk_only_line = 1"

    # Multi-invariant / multi-target attachment requires BOTH invariants & BOTH paths grounded.
    multi_ents = [
        {"id": "e1", "invariant_id": "INV-A", "target": [{"path": "src/a.py"}]},
        {"id": "e2", "invariant_id": "INV-B", "target": [{"path": "src/a.py"}]},
    ]
    hunk_item = {"path": "src/a.py", "diff": "+shared_code_line = 1\n"}
    stored_ab = {
        "INV-A": {"statement": "shared rule text for alpha"},
        "INV-B": {"statement": "shared rule text for beta"},
    }
    assert not stage2_knowledge._attach_entries_grounded(
        multi_ents,
        hunk_item,
        {"diff_quote": "shared_code_line = 1", "record_quote": "for alpha"},
        {},
        stored_ab,
    )
    assert not stage2_knowledge._attach_entries_grounded(
        [{"id": "e1", "invariant_id": "INV-A", "target": [{"path": "src/other.py"}]}],
        hunk_item,
        {"diff_quote": "shared_code_line = 1", "record_quote": "for alpha"},
        {},
        stored_ab,
    )
    # Single entry targeting BOTH src/a.py and ungrounded src/b.py is rejected.
    assert not stage2_knowledge._attach_entries_grounded(
        [
            {
                "id": "e1",
                "invariant_id": "INV-A",
                "target": [{"path": "src/a.py"}, {"path": "src/b.py"}],
            }
        ],
        hunk_item,
        {"diff_quote": "shared_code_line = 1", "record_quote": "shared rule text"},
        {},
        stored_ab,
    )
    assert stage2_knowledge._attach_entries_grounded(
        multi_ents,
        hunk_item,
        {"diff_quote": "shared_code_line = 1", "record_quote": "shared rule text"},
        {},
        stored_ab,
    )

    # Empty owned_entry_ids rejects foreign RLZ-* and unknown handoff:* covers.
    probs_own = stage2_dtos.validate_covers_ownership(
        [{"id": "RLZ-000001"}, {"handoff": "not-mine"}],
        subject="INV-111111",
        owned_entry_ids=frozenset(),
    )
    assert {p.code for p in probs_own} == {"foreign_cover_id", "unknown_handoff_cover"}

    # load_same_file_live_invariants preserves realization IDs, reads anchor.locator, skips retired status.
    sf_mem = tmp_path / "sf-mem"
    (sf_mem / "onboarding" / "src").mkdir(parents=True)
    (sf_mem / "knowledge" / "invariants").mkdir(parents=True)
    (sf_mem / "knowledge" / "invariants" / "INV-LIVE01.json").write_text(
        json.dumps({"id": "INV-LIVE01", "status": "accepted", "statement": "Live."}),
        encoding="utf-8",
    )
    (sf_mem / "knowledge" / "invariants" / "INV-RET001.json").write_text(
        json.dumps({"id": "INV-RET001", "status": "retired", "statement": "Retired."}),
        encoding="utf-8",
    )
    (sf_mem / "onboarding" / "src" / "m.py.json").write_text(
        json.dumps(
            {
                "realizes": [
                    {
                        "id": "RLZ-KEEP01",
                        "invariant": "INV-LIVE01",
                        "anchor": {"locator": {"kind": "symbol", "name": "run"}},
                    },
                    {"id": "RLZ-RET001", "invariant": "INV-RET001"},
                ]
            }
        ),
        encoding="utf-8",
    )
    per_file, _ = stage2_knowledge.load_same_file_live_invariants(sf_mem, ["src/m.py"])
    live_rows = per_file["src/m.py"]
    assert len(live_rows) == 1 and live_rows[0]["id"] == "INV-LIVE01"
    assert live_rows[0]["owned_entry_ids"] == ["RLZ-KEEP01"]
    assert live_rows[0]["realized_locators_in_file"] == [{"kind": "symbol", "name": "run"}]
    # _run_same_file persists the linked file path in res.linked_paths_by_inv for checkpoint restore.
    be_sf = _ScriptedBackend(
        replies=[{"items": [{"id": "src/m.py::INV-LIVE01", "verdict": "not_affected"}]}]
    )
    s2_sf = Stage2Result()
    stage2_knowledge._run_same_file(
        Stage2Inputs(
            cfg,
            _make_stage0(file_diffs={"src/m.py": "+x = 1\n"}),
            {},
            BatchModelClient(backend=be_sf, system_prompt="sys"),
            HandoffDraft(),
            ProvenanceLedger(),
        ),
        s2_sf,
        pctx,
        stage2_dtos.LocalHandleAllocator(run_tag="s2a"),
        per_file,
    )
    assert s2_sf.linked_paths_by_inv.get("INV-LIVE01") == ["src/m.py"]
    # _run_same_file deduplicates shared diffs and downgrades persistently ungrounded verdicts.
    ungrounded_sf = {
        "items": [
            {
                "id": "src/m.py::INV-LIVE01",
                "invariant_id": "INV-LIVE01",
                "path": "src/m.py",
                "verdict": "extended",
                "diff_quote": "invented diff text",
                "record_quote": "invented record text",
                "entries": [
                    {
                        "id": "e1",
                        "invariant_id": "INV-LIVE01",
                        "keep": ["statement"],
                        "target": [
                            {"path": "src/m.py", "locator": {"kind": "file"}, "rationale": "r"}
                        ],
                    }
                ],
                "records": [],
                "history_row": {
                    "subject": "INV-LIVE01",
                    "disposition": "extended",
                    "reason": "ungrounded",
                },
            }
        ]
    }
    be_sf_down = _ScriptedBackend(replies=[ungrounded_sf, ungrounded_sf])
    cl_sf_down = BatchModelClient(backend=be_sf_down, system_prompt="sys", shared_prefix="SH")
    s0_sf_down = _make_stage0(
        file_diffs={"src/m.py": "+UNIQUE_DIFF_TOKEN = 9\n"}, shared_prefix="SH"
    )
    s0_sf_down.shared_diff_files = frozenset({"src/m.py"})
    s0_sf_down.shared_has_verified_tests = True
    s2_sf_down, prov_sf_down = Stage2Result(), ProvenanceLedger()
    stage2_knowledge._run_same_file(
        Stage2Inputs(cfg, s0_sf_down, {}, cl_sf_down, HandoffDraft(), prov_sf_down),
        s2_sf_down,
        pctx,
        stage2_dtos.LocalHandleAllocator(run_tag="s2a"),
        per_file,
    )
    req0 = be_sf_down.requests[0].user_prompt
    assert "(see LEAF SHARED CONTEXT)" in req0 and "UNIQUE_DIFF_TOKEN" not in req0
    assert (
        "INV-LIVE01" not in s2_sf_down.same_file_flagged
        and cl_sf_down.telemetry.quote_downgrades == 1
        and any(
            a.get("kind") == "downgrade_same_file_ungrounded"
            for a in prov_sf_down.deterministic_alignments
        )
    )

    # Stage 2 prefix overflow restores full diffs instead of sending placeholder with prefix off.
    be_ovf = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": "INV-OVF1",
                        "disposition": "no_impact",
                        "history_row": {
                            "subject": "INV-OVF1",
                            "disposition": "no_impact",
                            "reason": "ok",
                        },
                    }
                ]
            }
        ],
        budget=4_000,
    )
    cl_ovf = BatchModelClient(backend=be_ovf, system_prompt="sys", shared_prefix="z " * 5_000)
    inp_ovf = Stage2Inputs(
        cfg,
        _make_stage0(
            file_diffs={"src/x.py": "+FULL_STAGE2_DIFF = 42\n"},
            shared_prefix="z " * 5_000,
        ),
        {},
        cl_ovf,
        HandoffDraft(),
        ProvenanceLedger(),
    )
    stage2_knowledge.exec_stage2_batch(
        inp_ovf,
        "invariants",
        [
            {
                "id": "INV-OVF1",
                "diffs": "<in shared context>",
                "_raw_diffs": {"src/x.py": "+FULL_STAGE2_DIFF = 42\n"},
            }
        ],
        pctx,
        (lambda _it, _ans: None,),
    )
    assert "+FULL_STAGE2_DIFF = 42" in be_ovf.requests[0].user_prompt
    assert "<in shared context>" not in be_ovf.requests[0].user_prompt
