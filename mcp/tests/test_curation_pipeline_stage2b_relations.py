"""Unit tests for Stage 2B families, dependents, locators, and stands_on_patch validation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.draft import (
    CallOrigin,
    EmittedBatch,
    HandoffDraft,
    ProvenanceLedger,
    register_emitted,
)
from agents_remember.application.curation_pipeline.prompts import (
    SOURCE_LOCATOR_SHAPES,
    STANDS_ON_LINK_SHAPES_NOTE,
    StagePromptContext,
    build_stage2a_knowledge_prompt,
    build_stage2b_prompt,
)
from agents_remember.application.curation_pipeline.stage2 import closure as stage2_closure
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.candidate_briefs import (
    build_family_candidate_briefs,
)
from agents_remember.application.curation_pipeline.stage2.closure import (
    sanitize_dependent_record,
)
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    Stage2Inputs,
    Stage2Result,
    exec_stage2_batch,
)
from agents_remember.application.curation_pipeline.stage2.relations import run_stage2b
from agents_remember.application.knowledge_worklist.code import CodeTrees
from agents_remember.application.knowledge_write_route import WriteSubmission, leaf_write_report
from agents_remember.application.knowledge_writer import handoff as ar_handoff
from agents_remember.application.knowledge_writer.handoff import read_locator
from agents_remember.application.knowledge_writer.stands_on_patch import (
    StandsOnPatchRequest,
    expand_stands_on_patch,
    parse_patch_target,
)
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.worktrees.worktree_contract import load_contract
from curation_pipeline_test_support import (
    _git_fixture,
    _make_cfg,
    _make_stage0,
    _real_bundle_fixture,
    _ScriptedBackend,
)


def _targets_err(targets: list[dict[str, Any]], subj: str) -> str | None:
    entry = {"id": "e1", "invariant_id": "INV-1", "keep": ["statement"], "target": targets}
    probs = stage2_dtos.validate_entry_problems(entry, subject=subj, new_rule=False)
    return stage2_dtos.format_validation_problems(probs) if probs else None


def _patch_err(rec: dict[str, Any], existing: list[dict[str, Any]], dep_id: str) -> str | None:
    probs = stage2_dtos.validate_stands_on_patch_problems(rec, existing, dep_id=dep_id)
    return stage2_dtos.format_validation_problems(probs) if probs else None


def test_stage2b_families_spillover_dependents_and_generic(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    (cfg.code_root / "docs").mkdir(parents=True, exist_ok=True)
    (cfg.code_root / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")
    (cfg.code_root / "docs" / "untouched.md").write_text("# Untouched\n", encoding="utf-8")
    fam_dir = cfg.memory_root / "knowledge" / "families"
    fam_dir.mkdir(parents=True)
    (fam_dir / "FAM-SPILL.json").write_text(
        json.dumps({"id": "FAM-SPILL", "members": ["INV-1"], "routes": ["src"]}),
        encoding="utf-8",
    )
    bundle = {
        "obligations": {
            "worklistItems": [
                {
                    "kind": "changed_document",
                    "subject": "DPD-1",
                    "facts": {"document": "docs/guide.md"},
                },
                {"kind": "reconsideration_candidate", "subject": "DEC-1"},
            ],
            "touchedStaleDependents": [
                {
                    "recordId": "DPD-1",
                    "document": "docs/guide.md",
                    "inChangedDocument": True,
                    "deferralIds": ["DEF-1"],
                },
                {
                    "recordId": "DPD-DEFERRED",
                    "document": "docs/untouched.md",
                    "deferred": True,
                    "inChangedDocument": False,
                },
            ],
        }
    }
    backend = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": "FAM-SPILL",
                        "disposition": "no_impact",
                        "history_row": {
                            "subject": "FAM-SPILL",
                            "disposition": "no_impact",
                            "examined": ["INV-1"],
                            "reason": "Unchanged.",
                        },
                    },
                    {
                        "id": "handoff:new-e",
                        "disposition": "no_family",
                        "history_row": {
                            "subject": "handoff:new-e",
                            "disposition": "no_family",
                            "considered": ["FAM-SPILL"],
                            "reason": "Standalone.",
                        },
                    },
                ]
            },
            {
                "items": [
                    {
                        "id": "DPD-1",
                        "action": "confirm",
                        "record": {"fields": {}},
                        "history_row": {
                            "disposition": "changed",
                            "effect": "clarify",
                            "reason": "ok",
                        },
                    },
                    {"id": "DPD-DEFERRED", "action": "skip_deferred_unedited"},
                ]
            },
            {
                "items": [
                    {
                        "id": "DEC-1",
                        "history_rows": [
                            {"subject": "DEC-1", "disposition": "no_impact", "reason": "Stands."}
                        ],
                    }
                ]
            },
        ]
    )
    client = BatchModelClient(backend=backend, system_prompt="sys")
    draft = HandoffDraft(entries=[{"id": "new-e", "kind": "clause"}])
    prov = ProvenanceLedger()
    res = Stage2Result(invariant_outcomes={"INV-1": {"disposition": "moved"}})
    pctx = StagePromptContext(leaf_id="261210-GCP-L3", task_doc_ref="t/03.json")
    run_stage2b(
        Stage2Inputs(
            cfg,
            _make_stage0(bundle=bundle, file_diffs={"docs/guide.md": "+updated\n"}),
            bundle,
            client,
            draft,
            prov,
        ),
        res,
        pctx,
        exec_stage2_batch,
    )
    assert "FAM-SPILL" in res.family_outcomes
    assert any(h["subject"] == "handoff:new-e" for h in draft.history)
    assert res.dependent_outcomes["DPD-DEFERRED"]["action"] == "skip_deferred_unedited"
    assert draft.records[0]["fields"]["resolveDeferrals"] == ["DEF-1"]
    assert "DEC-1" in res.generic_outcomes
    assert '"history_row":' in build_stage2b_prompt("families", [{"id": "FAM-1"}], pctx)
    assert '"history_row":' in build_stage2b_prompt("dependents", [{"id": "DPD-1"}], pctx)
    assert '"history_rows":' in build_stage2b_prompt("generic", [{"id": "DEC-1"}], pctx)

    # FAM-id#condition normalized via family_of & merged with reached_family; retired status skipped;
    # static-prefix family_briefs rendered ONCE before items (~24k for 2 items, not ~48k);
    # stored INV-* member route closure strips "routes" from keep.
    wl_merge = [
        {"kind": "reached_family", "subject": "FAM-MERGE1", "facts": {"members": ["INV-A"]}},
        {
            "kind": "family_route_condition",
            "subject": "FAM-MERGE1#route-added",
            "facts": {"route": "src/new"},
        },
    ]
    cat_merge = [
        {"id": "FAM-MERGE1", "status": "accepted", "members": ["INV-A"]},
        {"id": "FAM-RET001", "status": "retired", "members": ["INV-B"]},
    ]
    b_merge = {"familyCatalog": cat_merge, "obligations": {"worklistItems": wl_merge}}
    d_merge = HandoffDraft(
        entries=[
            {
                "id": "new-p",
                "title": "New rule",
                "statement": "Enforces bound.",
                "target": [{"path": "src/a.py"}],
            }
        ]
    )
    items_m = stage2_relations._collect_family_items(
        Stage2Inputs(
            cfg, _make_stage0(bundle=b_merge), b_merge, client, d_merge, ProvenanceLedger()
        ),
        Stage2Result(),
        wl_merge,
    )
    ids_m = [it["id"] for it in items_m]
    assert "FAM-MERGE1" in ids_m and "FAM-MERGE1#route-added" not in ids_m
    assert "FAM-RET001" not in ids_m
    prop_item = next(it for it in items_m if it["id"] == "handoff:new-p")
    assert prop_item["proposal"]["title"] == "New rule"
    for n_fams in (100, 1000):
        f_briefs = build_family_candidate_briefs(
            [{"id": f"FAM-{i:06d}", "guarantee": "x" * 210} for i in range(n_fams)]
        )
        p_two = build_stage2b_prompt(
            "families",
            [{"id": "handoff:a"}, {"id": "handoff:b"}],
            StagePromptContext("L1", "t", (), {}, (), f_briefs),
        )
        assert len(p_two) < 26_000, f"n={n_fams} duplicated family briefs: {len(p_two)}"
        assert p_two.count("FAM-000000") == 1
    # Route closure covers stored INV-* member gaining a new entry path and strips "routes" from keep.
    fam_mem = tmp_path / "fam-route-mem"
    (fam_mem / "knowledge" / "families").mkdir(parents=True)
    (fam_mem / "knowledge" / "families" / "FAM-RT0001-f.json").write_text(
        json.dumps(
            {
                "id": "FAM-RT0001",
                "status": "accepted",
                "members": ["INV-STORED1"],
                "routes": ["src/old"],
            }
        ),
        encoding="utf-8",
    )
    rt_draft = HandoffDraft(
        entries=[
            {"id": "e-new", "invariant_id": "INV-STORED1", "target": [{"path": "src/new/x.py"}]}
        ],
        records=[
            {
                "key": "FAM-RT0001",
                "kind": "family",
                "id": "FAM-RT0001",
                "keep": ["title", "routes"],
                "fields": {"members": ["INV-STORED1"]},
            }
        ],
    )
    stage2_closure.sync_family_member_routes(
        rt_draft, memory_root=fam_mem, provenance=ProvenanceLedger()
    )
    assert "src/new" in rt_draft.records[0]["fields"]["routes"]
    assert "routes" not in rt_draft.records[0].get("keep", [])
    # Stored family with no family patch in draft.records still gains synthesized route update & rerouted row.
    no_patch_dr = HandoffDraft(
        entries=[
            {"id": "s2a-0001", "invariant_id": "INV-STORED1", "target": [{"path": "src/new/b.py"}]}
        ],
        history=[
            {"subject": "FAM-RT0001", "disposition": "no_impact", "examined": ["INV-STORED1"]}
        ],
    )
    syn_chg = stage2_closure.sync_family_member_routes(
        no_patch_dr, memory_root=fam_mem, provenance=ProvenanceLedger()
    )
    assert syn_chg and len(no_patch_dr.records) == 1
    assert "src/new" in no_patch_dr.records[0]["fields"]["routes"]
    assert "routes" not in no_patch_dr.records[0].get("keep", [])
    assert no_patch_dr.history[0]["disposition"] == "rerouted"


def test_family_examined_and_stands_on_patch(tmp_path: Path) -> None:
    """Verify non-empty family examined coverage and stands_on_patch AR parsing."""
    non_empty_fam = {"id": "FAM-1", "family": {"id": "FAM-1", "members": ["INV-1"]}}
    empty_fam = {"id": "FAM-0", "family": {"id": "FAM-0", "members": []}}
    assert stage2_relations._validate_family_reply(
        non_empty_fam, {"disposition": "no_impact", "history_row": None}
    )
    assert stage2_relations._validate_family_reply(
        non_empty_fam,
        {
            "disposition": "no_impact",
            "history_row": {"subject": "FAM-1", "disposition": "no_impact"},
        },
    )
    chg_no_rec = stage2_relations._validate_family_reply(
        non_empty_fam,
        {
            "disposition": "changed",
            "records": [],
            "history_row": {
                "subject": "FAM-1",
                "disposition": "changed",
                "effect": "strengthen",
                "examined": ["INV-1"],
                "reason": "Guarantee updated.",
            },
        },
    )
    assert chg_no_rec is not None and "changed_family_requires_record" in chg_no_rec
    assert (
        stage2_relations._validate_family_reply(
            empty_fam,
            {
                "disposition": "no_impact",
                "history_row": {
                    "subject": "FAM-0",
                    "disposition": "no_impact",
                    "examined": [],
                    "reason": "Empty family.",
                },
            },
        )
        is None
    )

    # Retired family with a touched member still enters spillover family items for reached_family closure.
    fam_dir = tmp_path / "knowledge" / "families"
    fam_dir.mkdir(parents=True)
    (fam_dir / "FAM-RET001-retired.json").write_text(
        json.dumps(
            {
                "id": "FAM-RET001",
                "status": "retired",
                "members": ["INV-TOUCHED", "INV-SIBLING"],
            }
        ),
        encoding="utf-8",
    )
    spill = stage2_relations._disk_spillover_families(tmp_path, {"INV-TOUCHED"})
    assert [f["id"] for f in spill] == ["FAM-RET001"]
    assert stage2_relations._disk_spillover_families(tmp_path, {"INV-OTHER"}) == []

    dep_dir = tmp_path / "knowledge" / "dependents"
    dep_dir.mkdir(parents=True)
    (dep_dir / "DPD-1-doc.json").write_text(
        json.dumps(
            {
                "id": "DPD-1",
                "stands_on": [
                    {"kind": "file", "path": "a.py", "blob": "abc"},
                    {
                        "kind": "anchor",
                        "anchor": {
                            "path": "b.py",
                            "locator": {"kind": "symbol", "name": "fn"},
                            "blob": "def",
                        },
                    },
                    {"kind": "record", "id": "INV-1", "revision": 2, "heading": "Sec"},
                ],
            }
        ),
        encoding="utf-8",
    )
    existing = stage2_relations._load_existing_stands_on(tmp_path, "DPD-1")
    assert len(existing) == 3 and "blob" not in existing[0]
    item = {"id": "DPD-1", "document_edited": True, "existing_stands_on": existing}
    ok_hist = {"disposition": "changed", "effect": "clarify", "reason": "ok"}

    dup_err = stage2_relations._validate_dependent_reply(
        item,
        {
            "action": "confirm",
            "record": {
                "fields": {
                    "stands_on_patch": {
                        "keep_unchanged": True,
                        "add": [{"kind": "file", "path": "a.py"}],
                    }
                }
            },
            "history_row": ok_hist,
        },
    )
    assert dup_err and "already exists" in dup_err

    rem_err = stage2_relations._validate_dependent_reply(
        item,
        {
            "action": "confirm",
            "record": {
                "fields": {
                    "stands_on_patch": {
                        "keep_unchanged": True,
                        "remove": [{"kind": "file", "path": "b.py"}],
                    }
                }
            },
            "history_row": ok_hist,
        },
    )
    assert rem_err and "missing_stands_on_remove" in rem_err

    upd_err = stage2_relations._validate_dependent_reply(
        item,
        {
            "action": "confirm",
            "record": {
                "fields": {
                    "stands_on_patch": {
                        "keep_unchanged": True,
                        "update": [
                            {
                                "old": {"kind": "file", "path": "missing.py"},
                                "new": {"kind": "file", "path": "d.py"},
                            }
                        ],
                    }
                }
            },
            "history_row": ok_hist,
        },
    )
    assert upd_err and "missing_stands_on_update_old" in upd_err

    assert (
        stage2_relations._validate_dependent_reply(
            item,
            {
                "action": "confirm",
                "record": {
                    "fields": {
                        "stands_on_patch": {
                            "keep_unchanged": True,
                            "remove": [existing[1]],
                            "update": [
                                {"old": existing[0], "new": {"kind": "file", "path": "a2.py"}}
                            ],
                            "add": [{"kind": "file", "path": "c.py"}],
                        }
                    }
                },
                "history_row": ok_hist,
            },
        )
        is None
    )

    rec_san = sanitize_dependent_record(
        {
            "fields": {
                "stands_on_patch": {
                    "remove": [
                        {
                            "kind": "anchor",
                            "anchor": {
                                "path": "b.py",
                                "locator": {"kind": "symbol", "value": "fn"},
                            },
                        }
                    ]
                }
            }
        },
        "DPD-1",
        "docs/d.md",
        leaf_id="L3",
        unresolvable_links=[
            {
                "kind": "anchor",
                "anchor": {"path": "b.py", "locator": {"kind": "symbol", "name": "fn"}},
            }
        ],
    )
    assert len(rec_san["fields"]["stands_on_patch"]["remove"]) == 1


def test_canonical_read_locator_validation_and_prompt_parity() -> None:
    """Canonical read_locator validation, malformed target rejection, and 3-shape prompt parity."""
    for shape in SOURCE_LOCATOR_SHAPES:
        assert not isinstance(ar_handoff.read_locator(shape), str), f"rejected shape: {shape}"

    pctx = StagePromptContext(leaf_id="L3", task_doc_ref="t/leaf.json")
    unexp_prompt = build_stage2a_knowledge_prompt("unexplained_hunks", [{"id": "hunk:1"}], pctx)
    for kind in ('"kind":"symbol"', '"kind":"line_range"', '"kind":"file"'):
        assert kind in unexp_prompt

    subj = "hunk:sha256:ca3f7b5a952de82ce0980063272908f0a422ee7fcab10ec8ec97617867f7e224"
    valid_targets = [
        {
            "path": "a.py",
            "locator": {"kind": "symbol", "name": "_evaluate_external_spawner"},
            "rationale": "Symbol.",
        },
        {
            "path": "a.py",
            "locator": {"kind": "line_range", "start": 10, "end": 25},
            "rationale": "Range.",
        },
        {"path": "docs/guide.md", "locator": {"kind": "file"}, "rationale": "File."},
    ]
    assert _targets_err(valid_targets, subj) is None

    bad_cases: list[Any] = [
        {"kind": "constant", "name": "DETACHED_SEAT_SETTLE_S"},
        "file",
        {"kind": "line_range", "start": 25, "end": 10},
        {"kind": "symbol"},
    ]
    for bad_loc in bad_cases:
        err = _targets_err(
            [*valid_targets[:2], {"path": "a.py", "locator": bad_loc, "rationale": "Bad."}], subj
        )
        assert err is not None
        expected_msg = ar_handoff.read_locator(bad_loc)
        assert isinstance(expected_msg, str) and expected_msg in err

    nested_err = _targets_err(
        [{"locator": {"kind": "symbol", "name": "f", "path": "a.py"}, "rationale": "Nested."}],
        subj,
    )
    assert nested_err is not None


def test_flat_anchor_descriptor_unit() -> None:
    """Flat unresolvable anchor nests cleanly and malformed anchor never degrades to file."""
    flat_link = {
        "heading": None,
        "kind": "anchor",
        "locator": {"kind": "symbol", "name": "recover_role_registry"},
        "path": "mcp/src/agents_remember/cli/role_registry_recovery.py",
        "position": 18,
        "reason": "the symbol does not resolve uniquely at the code tree",
        "state": "stale",
    }
    rec = sanitize_dependent_record(
        {"fields": {"stands_on_patch": {"keep_unchanged": True}}},
        "DPD-327MNX",
        "docs/reference/runtime-layout.md",
        leaf_id="261112-BUG-L81",
        unresolvable_links=[flat_link],
    )
    rems = rec["fields"]["stands_on_patch"]["remove"]
    assert len(rems) == 1 and rems[0]["kind"] == "anchor"
    assert rems[0]["anchor"]["path"] == "mcp/src/agents_remember/cli/role_registry_recovery.py"
    assert rems[0]["anchor"]["locator"] == {"kind": "symbol", "name": "recover_role_registry"}
    parsed, err = parse_patch_target(rems[0], ar_handoff.read_locator)
    assert err is None and parsed is not None

    headed = sanitize_dependent_record(
        {"fields": {}},
        "DPD-1",
        "docs/d.md",
        leaf_id="L3",
        unresolvable_links=[
            {
                "kind": "anchor",
                "path": "a.py",
                "locator": {"kind": "symbol", "name": "f"},
                "heading": "Section A",
                "blob": "abc123",
            }
        ],
    )
    h_rem = headed["fields"]["stands_on_patch"]["remove"][0]
    assert h_rem["heading"] == "Section A"
    malformed = sanitize_dependent_record(
        {"fields": {}},
        "DPD-1",
        "docs/d.md",
        leaf_id="L3",
        unresolvable_links=[{"kind": "anchor", "path": "a.py"}],
    )
    m_rem = malformed["fields"]["stands_on_patch"]["remove"][0]
    assert m_rem["kind"] == "anchor"
    _, m_err = parse_patch_target(m_rem, ar_handoff.read_locator)
    assert m_err is not None


def test_real_writer_removes_flat_anchor(tmp_path: Path) -> None:
    """Real leaf_write_report(commit=False): flat unresolvable anchor actually removes the link."""
    code, mem, code_base, _ = _real_bundle_fixture(tmp_path)
    (code / "docs").mkdir(exist_ok=True)
    (code / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")
    _git_fixture(code, "add", "docs/guide.md")
    _git_fixture(code, "commit", "-q", "-m", "add guide")
    code_base = _git_fixture(code, "rev-parse", "HEAD")
    gate_blob = _git_fixture(code, "rev-parse", f"{code_base}:pkg/gate.py")
    base_tree = _git_fixture(code, "rev-parse", f"{code_base}^{{tree}}")
    trees = CodeTrees.open(code, base_tree, base_tree)
    gone_res = trees.resolve(
        "pkg/gate.py", {"kind": "symbol", "name": "gone_helper"}, gate_blob, gate_blob
    )
    assert gone_res is not None
    (mem / "knowledge" / "dependents").mkdir(parents=True, exist_ok=True)
    (mem / "knowledge" / "dependents" / "DPD-BBBBBB-guide.json").write_text(
        canonical_text(
            {
                "schema": "ar-dependent/v1",
                "id": "DPD-BBBBBB",
                "revision": 1,
                "document": "docs/guide.md",
                "stands_on": [
                    {"kind": "file", "path": "pkg/gate.py", "blob": gate_blob},
                    {
                        "kind": "anchor",
                        "anchor": {
                            "path": "pkg/gate.py",
                            "locator": {"kind": "symbol", "name": "gone_helper"},
                            "blob": gate_blob,
                            "content": gone_res.content,
                        },
                    },
                ],
                "confirmed": {
                    "task": "261210-GCP-L1",
                    "role": "curator",
                    "commit": code_base,
                    "statement": "Base.",
                },
                "origin": {"task": "261210-GCP-L1"},
            }
        ),
        encoding="utf-8",
    )
    _git_fixture(mem, "add", "-A")
    _git_fixture(mem, "commit", "-q", "-m", f"add dpd\n\nCode-Commit: {code_base}")
    mem_base = _git_fixture(mem, "rev-parse", "HEAD")
    coord = tmp_path / "coord"
    task_root = coord / "tasks" / "agents-remember" / "261210_guided-curation-pipeline"
    encl = task_root / "enclosures" / "261210-gcp-l3"
    encl.mkdir(parents=True)
    (task_root / "task.md").write_text("# Task\n", encoding="utf-8")
    contract_path = encl / "series-contract.md"
    contract_path.write_text(
        "---\nschema: ar-series-contract/v1\nschemaVersion: 1.0\nkind: leaf\n"
        "task_id: 261210_GUIDED-CURATION-PIPELINE\ntask_name: 261210_guided-curation-pipeline\n"
        "repo_name: agents-remember\nworkflow_kind: light-task\nmemory_mode: external\n"
        f"coordination:\n  root: {coord}\n  task_root: {task_root}\n"
        f"  series_contract_path: {contract_path}\n  task_artifact: {task_root / 'task.md'}\n"
        f"  worktree_group: {tmp_path}\n  leaf_id: 261210-GCP-L3\n"
        f"code:\n  repo_path: {code}\n  source_branch: main\n  work_branch: main\n"
        f"  base_commit: {code_base}\n  worktree: {code}\nlifecycle:\n  id: lf\n"
        f"memory:\n  mode: external\n  repo_path: {mem}\n  source_branch: main\n"
        f"  work_branch: main\n  base_commit: {mem_base}\n  worktree: {mem}\n"
        f"  ledger: {mem / 'memory.md'}\nhuman_review:\n  status: pending-review\n"
        "  approved_for_commit: no\ncloseout:\n  status: not-started\n---\n",
        encoding="utf-8",
    )
    contract = load_contract(contract_path)
    san_rec = sanitize_dependent_record(
        {"fields": {"stands_on_patch": {"keep_unchanged": True}}},
        "DPD-BBBBBB",
        "docs/guide.md",
        leaf_id="261210-GCP-L3",
        unresolvable_links=[
            {
                "heading": None,
                "kind": "anchor",
                "path": "pkg/gate.py",
                "locator": {"kind": "symbol", "name": "gone_helper"},
            }
        ],
    )
    draft, prov = HandoffDraft(), ProvenanceLedger()
    register_emitted(
        draft,
        prov,
        EmittedBatch(
            records=[san_rec],
            history_rows=[
                {
                    "subject": "DPD-BBBBBB",
                    "disposition": "changed",
                    "effect": "clarify",
                    "reason": "Removed gone_helper anchor.",
                }
            ],
        ),
        CallOrigin("call-0001", "stage2b_dependents", "sha1"),
    )
    rep = leaf_write_report(
        contract,
        WriteSubmission(
            document=draft.to_strict_dict(),
            handoff_path="handoff.json",
            authorization_ref="261210-GCP-L3",
            commit=False,
        ),
    )
    assert not isinstance(rep, str), rep
    doc = rep.to_document()
    assert doc.get("problems") == [], f"writer problems: {doc.get('problems')}"
    assert doc.get("state") == "planned"
    committed = leaf_write_report(
        contract,
        WriteSubmission(
            document=draft.to_strict_dict(),
            handoff_path="handoff.json",
            authorization_ref="261210-GCP-L3",
            commit=True,
        ),
    )
    assert not isinstance(committed, str) and committed.to_document().get("state") == "written"
    updated_dpd = json.loads(
        (mem / "knowledge" / "dependents" / "DPD-BBBBBB-guide.json").read_text(encoding="utf-8")
    )
    assert len(updated_dpd["stands_on"]) == 1
    assert updated_dpd["stands_on"][0]["kind"] == "file"
    assert "gone_helper" not in json.dumps(updated_dpd["stands_on"])


def test_dependent_confirm_requires_changed_and_admitted_effect_never_coerced() -> None:
    """Dependent confirm with record edit requires changed disposition and admitted effect without coercion."""
    prompt = build_stage2b_prompt(
        "dependents",
        [{"id": "DPD-Q4APMS", "dependent": {"recordId": "DPD-Q4APMS"}}],
        StagePromptContext(leaf_id="261210-GCP-L3", task_doc_ref="t/03.json"),
    )
    assert "`confirm`" in prompt and "`changed`" in prompt and "`effect`" in prompt
    assert 'NEVER `"history_row":null`' in prompt and 'plural `"history_rows"`' in prompt
    miss_h_err = stage2_relations._validate_dependent_reply(
        {
            "id": "DPD-Q4APMS",
            "document_edited": False,
            "deferred": False,
            "facts": {"stalenessState": "stale"},
        },
        {"id": "DPD-Q4APMS", "action": "confirm", "record": None, "history_row": None},
    )
    assert (
        miss_h_err is not None
        and "missing_dependent_history" in miss_h_err
        and "history_rows" in miss_h_err
        and "stale_dependent_requires_record" in miss_h_err
    )

    item = {"id": "DPD-Q4APMS", "document_edited": False, "existing_stands_on": []}
    bad_no_impact = {
        "id": "DPD-Q4APMS",
        "action": "confirm",
        "record": {
            "key": "DPD-Q4APMS",
            "kind": "dependent",
            "id": "DPD-Q4APMS",
            "fields": {"confirmed": {"statement": "Confirmed."}},
        },
        "history_row": {
            "subject": "DPD-Q4APMS",
            "disposition": "no_impact",
            "reason": "Document unchanged.",
        },
    }
    err = stage2_relations._validate_dependent_reply(item, bad_no_impact)
    assert err is not None and "changed" in err and "effect" in err
    assert bad_no_impact["history_row"]["disposition"] == "no_impact"
    assert "effect" not in bad_no_impact["history_row"]

    missing_eff = {
        **bad_no_impact,
        "history_row": {"subject": "DPD-Q4APMS", "disposition": "changed", "reason": "Confirmed."},
    }
    err_missing = stage2_relations._validate_dependent_reply(item, missing_eff)
    assert err_missing is not None and "effect" in err_missing
    assert "effect" not in missing_eff["history_row"]

    good_confirm = {
        **bad_no_impact,
        "history_row": {
            "subject": "DPD-Q4APMS",
            "disposition": "changed",
            "effect": "clarify",
            "reason": "Confirmed dependent against updated code.",
        },
    }
    assert stage2_relations._validate_dependent_reply(item, good_confirm) is None

    # Missing reason on dependent history_row is rejected by joint AR validation.
    assert (
        stage2_relations._validate_dependent_reply(
            item,
            {
                "action": "confirm",
                "history_row": {"subject": "DPD-Q4APMS", "disposition": "no_impact"},
            },
        )
        is not None
    )

    # no_impact stays valid when no record edit occurs; retire & redefer stay aligned.
    assert (
        stage2_relations._validate_dependent_reply(
            item,
            {
                "action": "confirm",
                "history_row": {
                    "subject": "DPD-Q4APMS",
                    "disposition": "no_impact",
                    "reason": "Document unchanged.",
                },
            },
        )
        is None
    )
    # Non-deleted documents refuse action='retire'; only verified deleted documents admit it
    # (and only with record=null and history_row disposition='retired', effect='retire').
    err_retire_live = stage2_relations._validate_dependent_reply(
        item,
        {
            "action": "retire",
            "record": None,
            "history_row": {
                "subject": "DPD-Q4APMS",
                "disposition": "retired",
                "effect": "retire",
                "reason": "Dependent retired after removal.",
            },
        },
    )
    assert err_retire_live is not None and "retire_requires_deleted_document" in err_retire_live

    deleted_item = {
        **item,
        "document_state": "deleted",
        "document_deleted": True,
        "document_edited": False,
    }
    err_retire_with_rec = stage2_relations._validate_dependent_reply(
        deleted_item,
        {
            "action": "retire",
            "record": bad_no_impact["record"],
            "history_row": {
                "subject": "DPD-Q4APMS",
                "disposition": "retired",
                "effect": "retire",
                "reason": "Dependent retired after removal.",
            },
        },
    )
    assert err_retire_with_rec is not None and "retire_forbids_record" in err_retire_with_rec
    assert (
        stage2_relations._validate_dependent_reply(
            deleted_item,
            {
                "action": "retire",
                "record": None,
                "history_row": {
                    "subject": "DPD-Q4APMS",
                    "disposition": "retired",
                    "effect": "retire",
                    "reason": "Dependent retired after tracked document deletion.",
                },
            },
        )
        is None
    )
    assert (
        stage2_relations._validate_dependent_reply(
            deleted_item,
            {
                "action": "retire",
                "record": None,
                "history_row": {
                    "subject": "DPD-Q4APMS",
                    "disposition": "changed",
                    "effect": "clarify",
                    "reason": "Wrong disposition.",
                },
            },
        )
        is not None
    )
    err_confirm_deleted = stage2_relations._validate_dependent_reply(
        deleted_item,
        good_confirm,
    )
    assert (
        err_confirm_deleted is not None
        and "deleted_document_requires_retire" in err_confirm_deleted
    )
    deferral_only_rec = {
        "key": "DPD-Q4APMS",
        "kind": "dependent",
        "id": "DPD-Q4APMS",
        "fields": {
            "defer": {
                "passage": "Section 1",
                "reason": "Deferred for follow-up.",
                "owner": "worker",
                "condition": {"note": "follow up later"},
            }
        },
    }
    assert (
        stage2_relations._validate_dependent_reply(
            item,
            {
                "action": "redefer",
                "record": deferral_only_rec,
                "history_row": {
                    "subject": "DPD-Q4APMS",
                    "disposition": "deferred",
                    "reason": "Deferred for follow-up.",
                },
            },
        )
        is None
    )
    assert (
        stage2_relations._validate_dependent_reply(
            item,
            {
                "action": "redefer",
                "record": deferral_only_rec,
                "history_row": {
                    "subject": "DPD-Q4APMS",
                    "disposition": "changed",
                    "effect": "clarify",
                },
            },
        )
        is not None
    )


def test_stands_on_patch_link_shapes_and_collect_all(tmp_path: Path) -> None:
    """AR-derived kind-first link shapes, collect-all errors, and empty-base guard."""
    prompt = build_stage2b_prompt(
        "dependents",
        [{"id": "DPD-TXRND9", "existing_stands_on": []}],
        StagePromptContext(leaf_id="261125-DEP-L15", task_doc_ref="t/15.json"),
    )
    assert STANDS_ON_LINK_SHAPES_NOTE in prompt
    assert '{"kind":"file","path":"<repo-rel>"}' in prompt
    assert '{"kind":"anchor","anchor":{"path":"<repo-rel>","locator":"<locator>"}}' in prompt
    assert '{"kind":"record","id":"<REC-ID>"}' in prompt

    existing = [{"kind": "file", "path": "mcp/src/a.py"}]
    flat_anchor_whole = {"kind": "anchor", "path": "mcp/src/b.py"}
    flat_anchor_path = {
        "kind": "anchor",
        "path": "mcp/src/b.py",
        "anchor": {"path": "mcp/src/b.py", "locator": {"kind": "symbol", "name": "ParseCache"}},
    }
    flat_anchor_both = {
        "kind": "anchor",
        "path": "mcp/src/b.py",
        "locator": {"kind": "symbol", "name": "ParseCache"},
    }
    nested_anchor = {
        "kind": "anchor",
        "anchor": {
            "path": "mcp/src/b.py",
            "locator": {"kind": "symbol", "name": "ParseCache"},
        },
    }

    rec_add_flat = {
        "fields": {
            "stands_on_patch": {
                "keep_unchanged": True,
                "add": [{"kind": "file", "path": "mcp/src/c.py"}, flat_anchor_whole],
            }
        }
    }
    err_add = _patch_err(rec_add_flat, existing, "DPD-TXRND9")
    assert err_add is not None and "unknown anchor link key(s) ['path']" in err_add

    err_add_dup = _patch_err(
        {"fields": {"stands_on_patch": {"keep_unchanged": True, "add": [flat_anchor_path]}}},
        existing,
        "DPD-TXRND9",
    )
    assert err_add_dup is not None and "unknown anchor link key(s) ['path']" in err_add_dup

    err_add_both = _patch_err(
        {"fields": {"stands_on_patch": {"keep_unchanged": True, "add": [flat_anchor_both]}}},
        existing,
        "DPD-TXRND9",
    )
    assert (
        err_add_both is not None
        and "unknown anchor link key(s) ['locator', 'path']" in err_add_both
    )

    # Empty existing_descriptors still validates stands_on_patch.add.
    err_empty_base = _patch_err(rec_add_flat, [], "DPD-TXRND9")
    assert err_empty_base is not None and "unknown anchor link key(s) ['path']" in err_empty_base

    # Collect-ALL errors in one pass across remove, update.old, update.new, and add.
    multi_err = _patch_err(
        {
            "fields": {
                "stands_on_patch": {
                    "keep_unchanged": True,
                    "remove": [flat_anchor_whole],
                    "update": [{"old": flat_anchor_path, "new": flat_anchor_both}],
                    "add": [existing[0], flat_anchor_whole],
                }
            }
        },
        existing,
        "DPD-TXRND9",
    )
    assert multi_err is not None
    assert "unknown anchor link key(s) ['path']" in multi_err
    assert "unknown anchor link key(s) ['locator', 'path']" in multi_err
    assert "duplicate_stands_on_add" in multi_err

    # Nested canonical form passes validator AND AR's real expand_stands_on_patch dry-run.
    rec_nested = {
        "fields": {
            "stands_on_patch": {
                "keep_unchanged": True,
                "add": [{"kind": "file", "path": "mcp/src/c.py"}, nested_anchor],
            }
        }
    }
    assert _patch_err(rec_nested, existing, "DPD-TXRND9") is None
    issues: list[tuple[str, str]] = []

    class _Op:
        def problem(self, where: str, message: str) -> None:
            issues.append((where, message))

    doc: dict[str, Any] = {"stands_on_patch": rec_nested["fields"]["stands_on_patch"]}
    ok = expand_stands_on_patch(
        cast(Any, _Op()),
        StandsOnPatchRequest(
            document=doc,
            before={"stands_on": existing},
            patch=doc["stands_on_patch"],
            where="records[1]",
        ),
        read_locator,
    )
    assert ok is True
    assert issues == []
    assert any(
        isinstance(d, dict)
        and d.get("kind") == "anchor"
        and d.get("anchor", {}).get("path") == "mcp/src/b.py"
        for d in doc["stands_on"]
    )
    assert tmp_path.is_dir()
