"""Unit tests for Stage 2A invariant triage, same-file screening, entries, and unexplained hunks."""

from __future__ import annotations

import json
from pathlib import Path

from agents_remember.application.curation_pipeline.assembler import (
    HandoffDraft,
    ProvenanceLedger,
)
from agents_remember.application.curation_pipeline.batching import (
    BatchModelClient,
)
from agents_remember.application.curation_pipeline.prompts import (
    ENTRY_KEEP_NOTE,
    LEAF_FAMILY_DISPOSITIONS,
    LEAF_INVARIANT_DISPOSITIONS,
    StagePromptContext,
    build_stage2a_knowledge_prompt,
)
from agents_remember.application.curation_pipeline.stage2 import knowledge as stage2_knowledge
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    Stage2Inputs,
    Stage2Result,
    load_same_file_live_invariants,
    run_stage2,
)
from agents_remember.application.curation_pipeline.stage2.relations import (
    Stage2BInputs,
    run_stage2b,
)
from agents_remember.application.knowledge_write_route import (
    WriteSubmission,
    leaf_write_report,
)
from agents_remember.application.knowledge_writer import handoff as ar_handoff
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
    backend = _ScriptedBackend(
        replies=[
            # INV-1 batch asks for `changed` with ungrounded quotes -> triggers single-item re-ask.
            {
                "items": [
                    {
                        "id": "INV-1",
                        "disposition": "changed",
                        "effect": "strengthen",
                        "diff_quote": "not_in_diff_at_all",
                        "record_quote": "not_in_record",
                        "reasoning": "Claimed change",
                    }
                ]
            },
            # Single-item re-ask still ungrounded -> downgraded fail-closed to `moved`.
            {
                "items": [
                    {
                        "id": "INV-1",
                        "disposition": "changed",
                        "effect": "strengthen",
                        "diff_quote": "still_not_in_diff",
                        "record_quote": "still_not_in_record",
                        "reasoning": "Claimed change",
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
                                "kind": "clause",
                                "invariant_id": "INV-2",
                                "statement": "Never truncate prompts.",
                            }
                        ],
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
    assert not any(h["subject"] == "hunk:src/a.py:20" for h in draft.history)


def test_stage2a_entry_shapes_use_read_handoff_shapes_and_proof_validation() -> None:
    """Verify Stage-2A prompt parity, bare-string proof and missing-rationale re-ask, and read_handoff_shapes."""
    prompt = build_stage2a_knowledge_prompt(
        "unexplained_hunks",
        [{"id": "hunk:sha256:abc"}],
        StagePromptContext(leaf_id="261210-GCP-L3", task_doc_ref="t/03.json"),
    )
    assert '"test": "<verified_test_nodeid>"' in prompt
    assert '"facet":' in prompt
    assert "realization_rationale" in prompt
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
    err_proofs = stage2_knowledge._validate_author_entry(r1_bad_proofs, "hunk:sha256:abc")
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
    err_rat = stage2_knowledge._validate_author_entry(no_rationale, "hunk:sha256:abc")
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
    assert stage2_knowledge._validate_author_entry(valid_author, "hunk:sha256:abc") is None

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
    inv_err = stage2_knowledge._validate_invariant_reply(
        {
            "id": "INV-BT54AJ",
            "disposition": "extended",
            "diff_quote": "def _evaluate_external_spawner(): pass",
            "record_quote": "attached-only confirmation holds",
            "entries": [
                {
                    "id": "ent-ext-1",
                    "invariant_id": "INV-BT54AJ",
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


def test_validators_collect_all_errors_without_short_circuiting() -> None:
    """Effect, quote, and entry-shape errors all surface together in one validate_item call."""
    pctx = StagePromptContext(leaf_id="L3", task_doc_ref="t/leaf.json")
    for kind in ("invariants", "same_file"):
        prompt = build_stage2a_knowledge_prompt(kind, [{"id": "INV-BT54AJ"}], pctx)
        assert '"target": [{"path":' in prompt
        assert '"rationale":' in prompt
        assert '"realization_rationale"' in prompt
        assert '"proofs": [{"test":' in prompt

    # Combined bad effect, ungrounded quote, and missing target rationale
    # MUST ALL appear in one combined error string so single-item re-ask sees every defect!
    multi_err = stage2_knowledge._validate_invariant_reply(
        {
            "id": "INV-BT54AJ",
            "disposition": "changed",
            "effect": "bogus_effect",
            "diff_quote": "not in diff",
            "record_quote": "not in record",
            "entries": [
                {
                    "id": "bt54aj-detached-external-fallback",
                    "invariant_id": "INV-BT54AJ",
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
    assert "requires valid effect" in multi_err
    assert "requires verbatim diff_quote and record_quote" in multi_err
    assert "realization_rationale_absent" in multi_err

    # Sibling dependent validator collects both RecordRow effect error and stands_on_patch error.
    dep_err = stage2_relations._validate_dependent_reply(
        {"DPD-1": {"recordId": "DPD-1", "deferred": False, "blockingChangedDocument": False}},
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
                "fields": {"stands_on_patch": {"add": [{"kind": "file", "path": "a.py"}]}},
            },
            "history_row": {"subject": "DPD-1", "disposition": "no_impact"},
        },
    )
    assert dep_err is not None
    assert "MIK-R53 rule 8" in dep_err
    assert "already exists in existing_stands_on" in dep_err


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
        inv_err = stage2_knowledge._validate_invariant_reply(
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
    assert stage2_knowledge._validate_unexplained_reply(
        {"id": "hunk:sha256:abc"},
        {
            "decision": "author",
            "history_rows": [{"subject": "hunk:sha256:abc", "disposition": "assigned"}],
        },
    )
    attach_ans = {
        "decision": "attach",
        "diff_quote": "+def enforce_inv_one():",
        "record_quote": "Invariant one always holds.",
        "entries": [{"id": "e1", "kind": "clause", "invariant_id": "INV-1", "keep": ["statement"]}],
        "history_rows": [{"subject": "hunk:sha256:abc", "disposition": "assigned"}],
    }
    assert (
        stage2_knowledge._validate_unexplained_reply({"id": "hunk:sha256:abc"}, attach_ans) is None
    )
    u_draft, u_prov = HandoffDraft(), ProvenanceLedger()
    u_ctx = stage2_knowledge._Stage2AContext(
        cfg,
        _make_stage0(),
        {},
        BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys"),
        u_draft,
        u_prov,
        Stage2Result(),
    )
    stage2_knowledge._apply_unexplained_decision(
        u_ctx,
        {
            "id": "hunk:sha256:abc",
            "hunk": {"path": "src/a.py", "diffText": "@@ -1 +1 @@\n+def enforce_inv_one():\n"},
        },
        attach_ans,
        type("_Call", (), {"call_id": "call-u1", "prompt_sha256": "sha"})(),
        inv_cat={"INV-1": {"id": "INV-1", "statement": "Invariant one always holds."}},
    )
    assert u_draft.history == []
    assert any(a["kind"] == "drop_stray_attach_hunk_row" for a in u_prov.deterministic_alignments)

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
    run_stage2b(
        Stage2BInputs(
            cfg=cfg,
            stage0=_make_stage0(),
            bundle={"familyCatalog": {"FAM-1": {"id": "FAM-1", "status": "accepted"}}},
            client=BatchModelClient(backend=fam_backend, system_prompt="sys"),
            draft=f_draft,
            provenance=f_prov,
            invariant_outcomes={},
            same_file_flagged=set(),
            family_outcomes={},
            dependent_outcomes={},
            generic_outcomes={},
        )
    )
    assert "effect" not in f_draft.history[0]
    assert any(
        a["kind"] == "strip_family_non_changed_effect" for a in f_prov.deterministic_alignments
    )


def test_entry_keep_note_parity_hint_and_real_attach_dry_run(tmp_path: Path) -> None:
    """Shared ENTRY_KEEP_NOTE across all 3 Stage-2A branches, hint echo, and real writer dry-run."""
    ctx = StagePromptContext(leaf_id="261130-FEA-L5", task_doc_ref="task.json")
    for kind in ("invariants", "same_file", "unexplained"):
        prompt = build_stage2a_knowledge_prompt(kind, [{"id": "item-1"}], ctx)
        assert ENTRY_KEEP_NOTE in prompt

    # Refusal on missing statement/keep echoes ENTRY_KEEP_NOTE verbatim; contradiction also refused.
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
    err = stage2_knowledge._validate_unexplained_reply(
        {"id": "hunk:sha256:abc"},
        {"decision": "attach", "entries": [raw_attach]},
        known_inv_ids=frozenset({"INV-4JD2MT"}),
    )
    assert err is not None
    assert "producer's verbatim text" in err
    assert ENTRY_KEEP_NOTE.strip() in err

    contradictory = {**raw_attach, "statement": "New wording.", "keep": ["statement"]}
    contra_err = stage2_knowledge._validate_unexplained_reply(
        {"id": "hunk:sha256:abc"},
        {"decision": "attach", "entries": [contradictory]},
        known_inv_ids=frozenset({"INV-4JD2MT"}),
    )
    assert contra_err is not None and ENTRY_KEEP_NOTE.strip() in contra_err

    # Deterministic keep:['statement'] normalization logs provenance and passes validator + real writer.
    prov = ProvenanceLedger()
    norm_attach = stage2_knowledge._normalize_unchanged_entry_keep(
        raw_attach, "hunk:sha256:abc", prov
    )
    assert norm_attach["keep"] == ["statement"]
    assert any(a["kind"] == "normalize_unchanged_entry_keep" for a in prov.deterministic_alignments)
    assert (
        stage2_knowledge._validate_unexplained_reply(
            {"id": "hunk:sha256:abc"},
            {"decision": "attach", "entries": [norm_attach]},
            known_inv_ids=frozenset({"INV-4JD2MT"}),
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
    attach_norm = stage2_knowledge._normalize_unchanged_entry_keep(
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
    prompt = build_stage2a_knowledge_prompt(
        "unexplained_hunks",
        [{"id": hunk_import, "hunk": {"path": "mcp/src/worktree_tools.py"}}],
        StagePromptContext(
            leaf_id="261125-DEP-L15",
            task_doc_ref="t/15.json",
            invariant_briefs=[{"id": inv_id, "title": "Prewarm decoupling", "statement": inv_stmt}],
        ),
    )
    assert "`no_invariant` (DEFAULT)" in prompt
    assert "NEVER for single-line imports, docstrings, or helper plumbing" in prompt
    assert "`author`: ONLY for a genuinely new cross-cutting architectural invariant" in prompt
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
    stage0 = _make_stage0()
    client = BatchModelClient(backend=backend, system_prompt="sys")
    draft = HandoffDraft()
    prov = ProvenanceLedger()
    result = Stage2Result()
    ctx = stage2_knowledge._Stage2AContext(
        cfg=cfg,
        stage0=stage0,
        bundle=bundle,
        client=client,
        draft=draft,
        provenance=prov,
        result=result,
    )
    stage2_knowledge._run_unexplained(ctx)

    # Zero re-asks (deterministic downgrade ONLY, 1 batch call).
    assert len(backend.requests) == 1
    assert client.telemetry.item_reasks == 0
    assert client.telemetry.quote_downgrades == 2
    assert client.telemetry.unexplained_attach_downgrades == 2
    assert len(result.quote_downgrades) == 2
    downgraded_subjs = {d["subject"] for d in result.quote_downgrades}
    assert downgraded_subjs == {hunk_import, hunk_doc}
    align_kinds = [
        a for a in prov.deterministic_alignments if a.get("kind") == "unexplained_attach_downgrade"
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
