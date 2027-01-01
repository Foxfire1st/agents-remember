"""Unit tests for Stage 2A unexplained criteria, keep-note parity, same-file reads, and overflow."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.draft import HandoffDraft, ProvenanceLedger
from agents_remember.application.curation_pipeline.prompts import (
    ENTRY_KEEP_NOTE,
    StagePromptContext,
    build_stage2a_knowledge_prompt,
)
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.curation_pipeline.stage2 import knowledge as stage2_knowledge
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    Stage2Inputs,
    Stage2Result,
)
from agents_remember.application.knowledge_write_route import WriteSubmission, leaf_write_report
from agents_remember.models.knowledge_files import unexplained as _unexp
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


def _write_attach_contract(tmp_path: Path, code: Path, mem: Path, bases: tuple[str, str]) -> Path:
    code_base, mem_base = bases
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
    return contract_path


def _assert_real_attach_dry_run(tmp_path: Path, prov: ProvenanceLedger) -> None:
    code, mem, code_base, mem_base = _real_bundle_fixture(tmp_path)
    (code / "pkg" / "gate.py").write_text(
        "def check_gate(x):\n    return x >= 1\n\n\ndef extra_note():\n    return 'ok'\n",
        encoding="utf-8",
    )
    contract = load_contract(_write_attach_contract(tmp_path, code, mem, (code_base, mem_base)))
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
    sub = WriteSubmission(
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
    )
    report = leaf_write_report(contract, sub)
    assert not isinstance(report, str)
    doc = report.to_document()
    assert doc["state"] == "planned", doc
    assert doc.get("problems") == [], f"writer problems: {doc.get('problems')}"
    blocking = [v for v in (doc.get("violations") or []) if not v.get("reportOnly")]
    assert blocking == [], f"blocking violations: {blocking}"


def test_entry_keep_note_parity_hint_and_real_attach_dry_run(tmp_path: Path) -> None:
    """Shared ENTRY_KEEP_NOTE across all 3 Stage-2A branches, AR decoder check, and real writer dry-run."""
    ctx = StagePromptContext(leaf_id="261130-FEA-L5", task_doc_ref="task.json")
    for kind in ("invariants", "same_file", "unexplained"):
        assert ENTRY_KEEP_NOTE in build_stage2a_knowledge_prompt(kind, [{"id": "item-1"}], ctx)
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
    assert err is not None and "producer's verbatim text" in err
    contradictory = {**raw_attach, "statement": "New wording.", "keep": ["statement"]}
    contra_err = stage2_knowledge._validate_unexplained(
        {"id": "hunk:sha256:abc"},
        {"decision": "attach", "entries": [contradictory]},
        frozenset({"INV-4JD2MT"}),
    )
    assert contra_err is not None and "entry_keep_scope_invalid" in contra_err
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
    _assert_real_attach_dry_run(tmp_path, prov)


def _attach_item(
    hunk_id: str,
    quotes: tuple[str, str],
    entry_spec: tuple[str, str, str, dict[str, Any], str],
) -> dict[str, Any]:
    eid, inv_id, path, locator, test_ref = entry_spec
    return {
        "id": hunk_id,
        "decision": "attach",
        "diff_quote": quotes[0],
        "record_quote": quotes[1],
        "reason": "Attach check.",
        "entries": [
            {
                "id": eid,
                "invariant_id": inv_id,
                "keep": ["statement"],
                "target": [{"path": path, "locator": locator, "rationale": "Realizes rule."}],
                "proofs": [{"test": test_ref, "facet": "checks rule"}],
            }
        ],
        "records": [],
        "history_rows": [],
    }


def _unexplained_attach_bundle(
    inv_id: str, inv_stmt: str, hunks: tuple[str, str, str]
) -> dict[str, Any]:
    h_imp, h_doc, h_real = hunks
    return {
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
                "rowSubject": h_imp,
                "coverageState": "covered",
                "path": "mcp/src/worktree_tools.py",
                "diffText": "@@ -15,2 +15,3 @@\n+from agents_remember.application.review_prewarm import request_prewarm\n",
            },
            {
                "rowSubject": h_doc,
                "coverageState": "covered",
                "path": "mcp/src/reviewed_content.py",
                "diffText": '@@ -1,1 +1,1 @@\n+"""Reviewed content helper module."""\n',
            },
            {
                "rowSubject": h_real,
                "coverageState": "covered",
                "path": "mcp/src/review_prewarm.py",
                "diffText": "@@ -40,2 +40,4 @@\n+def schedule_decoupled_prewarm(root):\n+    return spawn_detached(root)\n",
            },
        ],
    }


def _unexplained_attach_fixture() -> tuple[
    str, tuple[str, str, str], dict[str, Any], dict[str, Any]
]:
    inv_id = "INV-Z3JA5H"
    inv_stmt = "A successful leaf landing asks for at most one prewarm and never depends on it."
    h_imp, h_doc, h_real = (
        "hunk:sha256:" + ("1" * 64),
        "hunk:sha256:" + ("2" * 64),
        "hunk:sha256:" + ("3" * 64),
    )
    bundle = _unexplained_attach_bundle(inv_id, inv_stmt, (h_imp, h_doc, h_real))
    reply = {
        "items": [
            _attach_item(
                h_imp,
                ("", ""),
                (
                    "att-import",
                    inv_id,
                    "mcp/src/worktree_tools.py",
                    {"kind": "line_range", "start": 18, "end": 18},
                    "tests/t.py::test_a",
                ),
            ),
            _attach_item(
                h_doc,
                (
                    '"""Reviewed content helper module."""',
                    "completely invented quote not in invariant",
                ),
                (
                    "att-doc",
                    inv_id,
                    "mcp/src/reviewed_content.py",
                    {"kind": "line_range", "start": 1, "end": 1},
                    "tests/t.py::test_b",
                ),
            ),
            _attach_item(
                h_real,
                (
                    "def schedule_decoupled_prewarm(root):",
                    "asks for at most one prewarm and never depends on it",
                ),
                (
                    "att-real",
                    inv_id,
                    "mcp/src/review_prewarm.py",
                    {"kind": "symbol", "name": "schedule_decoupled_prewarm"},
                    "tests/t.py::test_c",
                ),
            ),
        ]
    }
    return inv_id, (h_imp, h_doc, h_real), bundle, reply


def test_unexplained_prompt_criteria_and_attach_quote_downgrade(tmp_path: Path) -> None:
    """All 3 unexplained criteria and deterministic quote-grounding downgrade on attach."""
    inv_id, (h_imp, h_doc, h_real), bundle, reply = _unexplained_attach_fixture()
    inv_stmt = bundle["invariantCatalog"][inv_id]["statement"]
    pctx = StagePromptContext(
        leaf_id="261125-DEP-L15",
        task_doc_ref="t/15.json",
        invariant_briefs=[{"id": inv_id, "title": "Prewarm decoupling", "statement": inv_stmt}],
    )
    prompt = build_stage2a_knowledge_prompt(
        "unexplained_hunks", [{"id": h_imp, "hunk": {"path": "mcp/src/worktree_tools.py"}}], pctx
    )
    for token in (
        "`no_invariant` (DEFAULT)",
        "`attach`",
        "`author`",
        '"diff_quote":',
        '"record_quote":',
        inv_stmt,
    ):
        assert token in prompt
    backend = _ScriptedBackend(replies=[reply])
    cfg = _make_cfg(tmp_path)
    client = BatchModelClient(backend=backend, system_prompt="sys")
    draft, prov, result = HandoffDraft(), ProvenanceLedger(), Stage2Result()
    stage2_knowledge._run_unexplained(
        Stage2Inputs(cfg, _make_stage0(bundle=bundle), bundle, client, draft, prov),
        result,
        pctx,
        stage2_dtos.LocalHandleAllocator(run_tag="s2a"),
    )
    assert len(backend.requests) == 1 and client.telemetry.item_reasks == 0
    assert (
        client.telemetry.quote_downgrades == 2
        and client.telemetry.unexplained_attach_downgrades == 2
    )
    assert {d["subject"] for d in result.quote_downgrades} == {h_imp, h_doc}
    aligns = [
        a for a in prov.deterministic_alignments if a.get("kind") == "downgrade_ungrounded_attach"
    ]
    assert {a["subject"] for a in aligns} == {h_imp, h_doc}
    assert len(draft.entries) == 1 and draft.entries[0]["invariant_id"] == inv_id
    assert draft.entries[0]["target"][0]["path"] == "mcp/src/review_prewarm.py"
    hist_by_subj = {h["subject"]: h for h in draft.history}
    assert hist_by_subj[h_imp]["disposition"] == "no_invariant"
    assert hist_by_subj[h_doc]["disposition"] == "no_invariant" and h_real not in hist_by_subj
    _assert_unexplained_identities_and_attach_grounding(cfg, client)
    _assert_same_file_locator_reads_and_downgrade(tmp_path, cfg, pctx)
    _assert_stage2_prefix_overflow_restores_diffs(cfg, pctx)


def _assert_multi_attach_grounding_and_empty_ownership() -> None:
    multi_ents = [
        {"id": "e1", "invariant_id": "INV-A", "target": [{"path": "src/a.py"}]},
        {"id": "e2", "invariant_id": "INV-B", "target": [{"path": "src/a.py"}]},
    ]
    hunk_item = {"path": "src/a.py", "diff": "+shared_code_line = 1\n"}
    stored_ab = {
        "INV-A": {"statement": "shared rule text for alpha"},
        "INV-B": {"statement": "shared rule text for beta"},
    }
    q_alpha = {"diff_quote": "shared_code_line = 1", "record_quote": "for alpha"}
    q_shared = {"diff_quote": "shared_code_line = 1", "record_quote": "shared rule text"}
    assert not stage2_knowledge._attach_entries_grounded(
        multi_ents, hunk_item, q_alpha, {}, stored_ab
    )
    assert not stage2_knowledge._attach_entries_grounded(
        [{"id": "e1", "invariant_id": "INV-A", "target": [{"path": "src/other.py"}]}],
        hunk_item,
        q_alpha,
        {},
        stored_ab,
    )
    assert not stage2_knowledge._attach_entries_grounded(
        [
            {
                "id": "e1",
                "invariant_id": "INV-A",
                "target": [{"path": "src/a.py"}, {"path": "src/b.py"}],
            }
        ],
        hunk_item,
        q_shared,
        {},
        stored_ab,
    )
    assert stage2_knowledge._attach_entries_grounded(multi_ents, hunk_item, q_shared, {}, stored_ab)
    probs_own = stage2_dtos.validate_covers_ownership(
        [{"id": "RLZ-000001"}, {"handoff": "not-mine"}],
        subject="INV-111111",
        owned_entry_ids=frozenset(),
    )
    assert {p.code for p in probs_own} == {"foreign_cover_id", "unknown_handoff_cover"}


def _assert_unexplained_identities_and_attach_grounding(cfg: Any, client: BatchModelClient) -> None:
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
    assert len(collected) == 1 and collected[0]["id"] == canon_hs
    assert re.match(_unexp.ROW_SUBJECT_PATTERN, collected[0]["id"])
    assert collected[0]["diff"] == "+hunk_only_line = 1"
    _assert_multi_attach_grounding_and_empty_ownership()


def _seed_same_file_live_memory(tmp_path: Path) -> dict[str, list[dict[str, Any]]]:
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
    return per_file


def _assert_same_file_locator_reads_and_downgrade(
    tmp_path: Path, cfg: Any, pctx: StagePromptContext
) -> None:
    per_file = _seed_same_file_live_memory(tmp_path)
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
    be_down = _ScriptedBackend(replies=[ungrounded_sf, ungrounded_sf])
    cl_down = BatchModelClient(backend=be_down, system_prompt="sys", shared_prefix="SH")
    s0_down = _make_stage0(file_diffs={"src/m.py": "+UNIQUE_DIFF_TOKEN = 9\n"}, shared_prefix="SH")
    s0_down.shared_diff_files = frozenset({"src/m.py"})
    s0_down.shared_has_verified_tests = True
    s2_down, prov_down = Stage2Result(), ProvenanceLedger()
    stage2_knowledge._run_same_file(
        Stage2Inputs(cfg, s0_down, {}, cl_down, HandoffDraft(), prov_down),
        s2_down,
        pctx,
        stage2_dtos.LocalHandleAllocator(run_tag="s2a"),
        per_file,
    )
    req0 = be_down.requests[0].user_prompt
    assert "(see LEAF SHARED CONTEXT)" in req0 and "UNIQUE_DIFF_TOKEN" not in req0
    assert "INV-LIVE01" not in s2_down.same_file_flagged and cl_down.telemetry.quote_downgrades == 1
    assert any(
        a.get("kind") == "downgrade_same_file_ungrounded"
        for a in prov_down.deterministic_alignments
    )


def _assert_stage2_prefix_overflow_restores_diffs(cfg: Any, pctx: StagePromptContext) -> None:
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
            file_diffs={"src/x.py": "+FULL_STAGE2_DIFF = 42\n"}, shared_prefix="z " * 5_000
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
