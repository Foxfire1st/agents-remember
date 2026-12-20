"""Unit tests for Stage 2B generic record validation, keep-list sanitation, and family coverage."""

from __future__ import annotations

import json
from pathlib import Path

from agents_remember.application.curation_pipeline.alignments import (
    normalize_history_row_for_handoff,
)
from agents_remember.application.curation_pipeline.assembler import (
    CallOrigin,
    EmittedBatch,
    HandoffDraft,
    ProvenanceLedger,
    register_emitted,
)
from agents_remember.application.curation_pipeline.batching import (
    BatchModelClient,
)
from agents_remember.application.curation_pipeline.config import (
    PipelineARSettings,
    PipelineConfig,
)
from agents_remember.application.curation_pipeline.prompts import (
    FAMILY_NO_BECAUSE_NOTE,
    StagePromptContext,
    build_stage2a_knowledge_prompt,
    build_stage2b_prompt,
    build_stage3_repair_prompt,
)
from agents_remember.application.curation_pipeline.stage2 import knowledge as stage2_knowledge
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.relations import (
    Stage2BInputs,
)
from agents_remember.application.curation_pipeline.stage3 import publish as stage3_publish
from agents_remember.application.knowledge_worklist.code import CodeTrees
from agents_remember.application.knowledge_write_route import (
    WriteSubmission,
    leaf_write_report,
)
from agents_remember.application.knowledge_writer import handoff as ar_handoff
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files.history import (
    RECORD_DISPOSITIONS,
    RECORD_ROW_PREFIXES,
)
from agents_remember.worktrees.worktree_contract import load_contract
from curation_pipeline_test_support import (
    _git_fixture,
    _make_cfg,
    _make_stage0,
    _real_bundle_fixture,
    _ScriptedBackend,
)


def test_generic_subject_normalization_record_validation_and_weakness_dry_run(
    tmp_path: Path,
) -> None:
    """Generic prompt parity, prefix normalization logged in provenance, RecordRow validation, and weakness dry-run."""
    pctx = StagePromptContext(leaf_id="L3", task_doc_ref="t/leaf.json")
    gen_prompt = build_stage2b_prompt(
        "generic_worklist",
        [
            {
                "id": "weakness_anchor:WKN-HSBTYW",
                "item": {"kind": "weakness_anchor", "subject": "WKN-HSBTYW"},
            }
        ],
        pctx,
    )
    assert 'item["subject"]' in gen_prompt
    for prefix in RECORD_ROW_PREFIXES:
        assert prefix in gen_prompt
    for disp in RECORD_DISPOSITIONS:
        assert disp in gen_prompt
    assert "link_target" in gen_prompt

    # Unrelated subject is refused with expected-vs-received guidance.
    wkn_item = {
        "id": "weakness_anchor:WKN-HSBTYW",
        "item": {"kind": "weakness_anchor", "subject": "WKN-HSBTYW"},
    }
    unrelated_err = stage2_relations._validate_generic_reply(
        wkn_item,
        {
            "history_rows": [
                {"subject": "WKN-OTHER1", "disposition": "no_impact", "reason": "Wrong."}
            ]
        },
    )
    assert unrelated_err is not None
    assert "WKN-HSBTYW" in unrelated_err and "WKN-OTHER1" in unrelated_err

    # Invalid RecordRow disposition/effect triggers actionable re-ask.
    bad_eff_err = stage2_relations._validate_generic_reply(
        wkn_item,
        {
            "history_rows": [
                {"subject": "WKN-HSBTYW", "disposition": "changed", "reason": "Missing effect."}
            ]
        },
    )
    assert bad_eff_err is not None and "effect" in bad_eff_err
    bad_def_err = stage2_relations._validate_generic_reply(
        wkn_item,
        {
            "history_rows": [
                {"subject": "WKN-HSBTYW", "disposition": "deferred", "reason": "Not DPD."}
            ]
        },
    )
    assert bad_def_err is not None and "DPD-*" in bad_def_err
    assert (
        stage2_relations._validate_generic_reply(
            wkn_item,
            {
                "history_rows": [
                    {"subject": "WKN-HSBTYW", "disposition": "no_impact", "reason": "Stands."}
                ]
            },
        )
        is None
    )

    # End-to-end _run_generic: prefixed variant 'weakness:WKN-HSBTYW' normalizes to 'WKN-HSBTYW'
    # (logged in provenance) and passes real leaf_write_report(commit=False) dry-run with 0 problems!
    code, mem, code_base, _ = _real_bundle_fixture(tmp_path)
    gate_blob = _git_fixture(code, "rev-parse", f"{code_base}:pkg/gate.py")
    base_tree = _git_fixture(code, "rev-parse", f"{code_base}^{{tree}}")
    trees = CodeTrees.open(code, base_tree, base_tree)
    res = trees.resolve(
        "pkg/gate.py", {"kind": "symbol", "name": "check_gate"}, gate_blob, gate_blob
    )
    assert res is not None
    (mem / "knowledge" / "weaknesses").mkdir(parents=True, exist_ok=True)
    (mem / "knowledge" / "weaknesses" / "WKN-HSBTYW-gate-debt.json").write_text(
        canonical_text(
            {
                "schema": "ar-weakness/v1",
                "id": "WKN-HSBTYW",
                "revision": 1,
                "state": "open",
                "kind": "debt",
                "statement": "Check gate debt.",
                "seen": {"task": "261210-GCP-L1", "role": "curator"},
                "anchor": {
                    "path": "pkg/gate.py",
                    "locator": {"kind": "symbol", "name": "check_gate"},
                    "blob": gate_blob,
                    "content": res.content,
                },
                "origin": {"task": "261210-GCP-L1"},
            }
        ),
        encoding="utf-8",
    )
    _git_fixture(mem, "add", "-A")
    _git_fixture(mem, "commit", "-q", "-m", f"add wkn\n\nCode-Commit: {code_base}")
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
    cfg = PipelineConfig(
        contract_path=contract_path,
        code_root=code,
        memory_root=mem,
        out_dir=tmp_path / "out",
        config_path=tmp_path / "settings.json",
        ar=PipelineARSettings(repo_id="agents-remember", coordination_root=coord),
    )
    bundle = {
        "obligations": {
            "worklistItems": [
                {
                    "kind": "weakness_anchor",
                    "subject": "WKN-HSBTYW",
                    "recordPath": "knowledge/weaknesses/WKN-HSBTYW-gate-debt.json",
                }
            ]
        }
    }
    backend = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": "weakness_anchor:WKN-HSBTYW",
                        "reasoning": "Anchor unchanged.",
                        "entries": [],
                        "records": [],
                        "history_rows": [
                            {
                                "subject": "weakness:WKN-HSBTYW",
                                "disposition": "no_impact",
                                "reason": "The weakness still stands unchanged.",
                            }
                        ],
                    }
                ]
            }
        ]
    )
    client = BatchModelClient(backend=backend, system_prompt="sys")
    draft, prov = HandoffDraft(), ProvenanceLedger()
    stage2_relations._run_generic(
        Stage2BInputs(
            cfg=cfg,
            stage0=_make_stage0(bundle=bundle),
            bundle=bundle,
            client=client,
            draft=draft,
            provenance=prov,
            invariant_outcomes={},
            same_file_flagged=set(),
            family_outcomes={},
            dependent_outcomes={},
            generic_outcomes={},
        )
    )
    assert [h["subject"] for h in draft.history] == ["WKN-HSBTYW"]
    assert any(
        a.get("kind") == "generic_subject_prefix_normalized"
        and a.get("raw_subject") == "weakness:WKN-HSBTYW"
        and a.get("normalized_subject") == "WKN-HSBTYW"
        for a in prov.deterministic_alignments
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


def test_entry_statement_keep_and_family_generic_keep_dry_run(tmp_path: Path) -> None:
    """Verify read_entry_keep_and_scope in Stage 2A, KEEPABLE_FIELDS, and family/generic keep dry-run."""
    pctx = StagePromptContext(leaf_id="L3", task_doc_ref="t/leaf.json")
    inv_prompt = build_stage2a_knowledge_prompt("invariants", [{"id": "INV-MNRPTE"}], pctx)
    assert '"statement"' in inv_prompt and '"keep": ["statement"]' in inv_prompt

    # Entry omitting statement and keep:['statement'] is caught in Stage 2A.
    missing_stmt = {
        "id": "ENT-261112-L86-MNRPTE-RLZ1",
        "invariant_id": "INV-MNRPTE",
        "target": [
            {
                "path": "pkg/gate.py",
                "locator": {"kind": "symbol", "name": "check_gate"},
                "rationale": "Enforces the guarantee.",
            }
        ],
    }
    err = stage2_knowledge._validate_entry_shape(missing_stmt, "INV-MNRPTE")
    assert err is not None
    assert "an invariant's 'statement' is the producer's verbatim text" in err

    # With statement OR keep:['statement'], _validate_entry_shape passes cleanly!
    assert (
        stage2_knowledge._validate_entry_shape(
            {**missing_stmt, "statement": "Must hold."}, "INV-MNRPTE"
        )
        is None
    )
    assert (
        stage2_knowledge._validate_entry_shape(
            {**missing_stmt, "keep": ["statement"]}, "INV-MNRPTE"
        )
        is None
    )

    # Real leaf_write_report(commit=False) dry-run on invariant entry and family keep sanitization.
    # (from handoff:* assigned update looking up stored FAM by r.get('id')!) + _run_generic keep!
    code, mem, code_base, _ = _real_bundle_fixture(tmp_path)
    (mem / "knowledge" / "families" / "FAM-8SX6BT-short-form.json").write_text(
        canonical_text(
            {
                "schema": "ar-family/v1",
                "id": "FAM-8SX6BT",
                "revision": 1,
                "status": "accepted",
                "title": "Short form family",
                "guarantee": "Short form stays bounded.",
                "members": ["INV-AAAAAA"],
                "routes": ["pkg"],
                "admission": {
                    "criteria": ["joint_guarantee"],
                    "justification": "Shared packaging bound across modules.",
                },
                "origin": {"task": "261210-GCP-L1"},
            }
        ),
        encoding="utf-8",
    )
    _git_fixture(mem, "add", "-A")
    _git_fixture(mem, "commit", "-q", "-m", f"add fam with admission\n\nCode-Commit: {code_base}")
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
    cfg = PipelineConfig(
        contract_path=contract_path,
        code_root=code,
        memory_root=mem,
        out_dir=tmp_path / "out",
        config_path=tmp_path / "settings.json",
        ar=PipelineARSettings(repo_id="agents-remember", coordination_root=coord),
    )

    # _run_families: handoff:* assigned updates FAM-8SX6BT omitting 'admission' from keep ->
    # sanitize_record_for_store looks up FAM-8SX6BT by r.get('id') and preserves 'admission'!
    fam_bundle = {
        "obligations": {"worklistItems": []},
        "familyCatalog": {
            "FAM-8SX6BT": {"id": "FAM-8SX6BT", "members": ["INV-AAAAAA"], "routes": ["pkg"]}
        },
    }
    fam_backend = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": "FAM-AAAAAA",
                        "disposition": "no_impact",
                        "records": [],
                        "history_row": {
                            "subject": "FAM-AAAAAA",
                            "disposition": "no_impact",
                            "examined": ["INV-AAAAAA"],
                            "reason": "Unchanged.",
                        },
                    },
                    {
                        "id": "FAM-8SX6BT",
                        "disposition": "assigned",
                        "records": [
                            {
                                "key": "FAM-8SX6BT",
                                "kind": "family",
                                "id": "FAM-8SX6BT",
                                "keep": ["guarantee", "title"],
                                "fields": {
                                    "members": ["INV-AAAAAA", "handoff:call-0001-new-ent"],
                                    "routes": ["pkg"],
                                },
                            }
                        ],
                        "history_row": {
                            "subject": "FAM-8SX6BT",
                            "disposition": "assigned",
                            "examined": ["INV-AAAAAA"],
                            "reason": "Assigned new entry.",
                        },
                    },
                    {
                        "id": "handoff:call-0001-new-ent",
                        "disposition": "assigned",
                        "records": [
                            {
                                "key": "FAM-8SX6BT",
                                "kind": "family",
                                "id": "FAM-8SX6BT",
                                "keep": ["guarantee", "title"],
                                "fields": {
                                    "members": ["INV-AAAAAA", "handoff:call-0001-new-ent"],
                                    "routes": ["pkg"],
                                },
                            }
                        ],
                        "history_row": None,
                    },
                ]
            }
        ]
    )
    draft, prov = HandoffDraft(), ProvenanceLedger()
    register_emitted(
        draft,
        prov,
        EmittedBatch(
            entries=[
                {
                    "id": "new-ent",
                    "title": "New gate rule",
                    "statement": "Gate checks positive values.",
                    "scope": {
                        "applicability": "All gate calls.",
                        "conditions": ["x is int"],
                        "exclusions": ["tests"],
                    },
                    "admission": {
                        "criteria": ["prevents_costly_mistake"],
                        "justification": "Guards invalid gate input.",
                    },
                    "target": [
                        {
                            "path": "pkg/gate.py",
                            "locator": {"kind": "symbol", "name": "check_gate"},
                            "rationale": "Enforces positive gate.",
                        }
                    ],
                },
                {
                    "id": "inv-upd-ent",
                    "invariant_id": "INV-AAAAAA",
                    "statement": "Gate must check positive x strictly.",
                    "target": [
                        {
                            "path": "pkg/gate.py",
                            "locator": {"kind": "symbol", "name": "check_gate"},
                            "rationale": "Updated gate check.",
                        }
                    ],
                },
            ],
            records=[
                {
                    "key": "INV-AAAAAA",
                    "kind": "invariant",
                    "id": "INV-AAAAAA",
                    "keep": ["admission", "applicability", "conditions", "exclusions"],
                    "fields": {"statement": "Gate must check positive x strictly."},
                }
            ],
            history_rows=[
                {
                    "subject": "INV-AAAAAA",
                    "disposition": "changed",
                    "effect": "strengthen",
                    "covers": [{"handoff": "call-0001-inv-upd-ent"}],
                    "reason": "Tightened gate.",
                }
            ],
        ),
        CallOrigin("call-0001", "stage2a_invariants", "sha"),
    )
    stage2_relations._run_families(
        Stage2BInputs(
            cfg=cfg,
            stage0=_make_stage0(bundle=fam_bundle),
            bundle=fam_bundle,
            client=BatchModelClient(backend=fam_backend, system_prompt="sys"),
            draft=draft,
            provenance=prov,
            invariant_outcomes={"INV-AAAAAA": {"disposition": "changed"}},
            same_file_flagged=set(),
            family_outcomes={},
            dependent_outcomes={},
            generic_outcomes={},
        )
    )
    fam_rec = next(r for r in draft.records if r.get("id") == "FAM-8SX6BT")
    assert "admission" in (fam_rec.get("keep") or ())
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

    # _run_generic twin call site also sanitizes FAM-*.keep against stored record!
    gen_bundle = {
        "obligations": {
            "worklistItems": [
                {
                    "kind": "touched_record",
                    "subject": "FAM-8SX6BT",
                    "recordPath": "knowledge/families/FAM-8SX6BT-short-form.json",
                }
            ]
        }
    }
    gen_backend = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": "touched_record:FAM-8SX6BT",
                        "records": [
                            {
                                "key": "FAM-8SX6BT",
                                "kind": "family",
                                "id": "FAM-8SX6BT",
                                "keep": ["title"],
                                "fields": {
                                    "guarantee": "Updated guarantee.",
                                    "members": ["INV-AAAAAA"],
                                    "routes": ["pkg"],
                                },
                            }
                        ],
                        "history_rows": [],
                    }
                ]
            }
        ]
    )
    gen_draft, gen_prov = HandoffDraft(), ProvenanceLedger()
    stage2_relations._run_generic(
        Stage2BInputs(
            cfg=cfg,
            stage0=_make_stage0(bundle=gen_bundle),
            bundle=gen_bundle,
            client=BatchModelClient(backend=gen_backend, system_prompt="sys"),
            draft=gen_draft,
            provenance=gen_prov,
            invariant_outcomes={},
            same_file_flagged=set(),
            family_outcomes={},
            dependent_outcomes={},
            generic_outcomes={},
        )
    )
    assert "admission" in (gen_draft.records[0].get("keep") or ())


def test_family_examined_full_coverage_and_committed_mqc_records(tmp_path: Path) -> None:
    """Full family examined coverage, committed disk affected.records, and undefined handoff guard."""
    # defensive extraction from both fam_meta.members & facts.members (str or dict).
    all_seven = [
        "INV-T50898",
        "INV-47NR7E",
        "INV-9Z6T69",
        "INV-M36NT5",
        "INV-8F4C0F",
        "INV-ZYKN6P",
        "INV-XXG2W0",
    ]
    assert stage2_relations._stored_family_member_ids(
        {
            "members": ["INV-T50898", {"id": "INV-47NR7E"}, "handoff:new1"],
            "facts": {"members": [{"id": "INV-47NR7E"}, {"id": "INV-9Z6T69"}, "INV-M36NT5"]},
        }
    ) == ["INV-T50898", "INV-47NR7E", "INV-9Z6T69", "INV-M36NT5"]

    fam_item = {"id": "FAM-0TR1G5", "family": {"id": "FAM-0TR1G5", "members": all_seven}}
    partial_err = stage2_relations._validate_family_reply(
        fam_item,
        {
            "disposition": "no_impact",
            "history_row": {
                "subject": "FAM-0TR1G5",
                "disposition": "no_impact",
                "examined": all_seven[:4],
                "reason": "Partial.",
            },
        },
    )
    assert partial_err is not None
    for missing_id in all_seven[4:]:
        assert missing_id in partial_err

    # Also enforce when members live only under facts.members (dict shape).
    facts_fam_item = {
        "id": "FAM-0TR1G5",
        "family": {"id": "FAM-0TR1G5", "facts": {"members": [{"id": m} for m in all_seven]}},
    }
    facts_err = stage2_relations._validate_family_reply(
        facts_fam_item,
        {
            "disposition": "no_impact",
            "history_row": {
                "subject": "FAM-0TR1G5",
                "disposition": "no_impact",
                "examined": all_seven[:5],
                "reason": "Partial facts.",
            },
        },
    )
    assert facts_err is not None and "INV-ZYKN6P" in facts_err and "INV-XXG2W0" in facts_err

    assert (
        stage2_relations._validate_family_reply(
            fam_item,
            {
                "disposition": "no_impact",
                "history_row": {
                    "subject": "FAM-0TR1G5",
                    "disposition": "no_impact",
                    "examined": all_seven,
                    "reason": "Examined all 7 stored members.",
                },
            },
        )
        is None
    )

    # post-commit MQC affected.records reads committed disk record (with minted INV-7K90B7,
    # WITHOUT stale pre-commit handoff:* handle from ctx.draft.records).
    fam_dir = tmp_path / "knowledge" / "families"
    fam_dir.mkdir(parents=True)
    (fam_dir / "FAM-8SX6BT-family.json").write_text(
        json.dumps(
            {
                "id": "FAM-8SX6BT",
                "schema": "ar-family/v1",
                "title": "Test family",
                "members": ["INV-EXISTING", "INV-7K90B7"],
                "revision": 3,
            }
        ),
        encoding="utf-8",
    )
    draft = HandoffDraft(
        entries=[{"id": "entry-minted-001", "kind": "clause", "statement": "Minted."}],
        records=[
            {
                "key": "FAM-8SX6BT",
                "kind": "family",
                "id": "FAM-8SX6BT",
                "fields": {"members": ["INV-EXISTING", "handoff:entry-minted-001"]},
            }
        ],
        history=[
            {
                "subject": "FAM-8SX6BT",
                "disposition": "no_impact",
                "examined": ["INV-EXISTING"],
                "reason": "Before mint.",
            }
        ],
    )
    findings = [
        {
            "kind": "reached_family",
            "subject": "FAM-8SX6BT",
            "reason": "Family FAM-8SX6BT does not examine INV-7K90B7.",
        }
    ]
    affected = stage3_publish._select_affected_committed(tmp_path, draft, findings)
    assert affected["entries"] == []
    assert len(affected["records"]) == 1
    committed_fam = affected["records"][0]
    assert committed_fam["id"] == "FAM-8SX6BT"
    assert "INV-7K90B7" in committed_fam["members"]
    assert "handoff:entry-minted-001" not in committed_fam["members"]
    assert [h["subject"] for h in affected["history"]] == ["FAM-8SX6BT"]

    # Pre-mutation guard rejects undefined handoff:* in post-commit MQC upsert_records.
    refusals = stage3_publish._check_patch_record_keys(
        {
            "upsert_records": [
                {
                    "key": "FAM-8SX6BT",
                    "kind": "family",
                    "id": "FAM-8SX6BT",
                    "fields": {
                        "members": ["INV-EXISTING", "INV-7K90B7", "handoff:entry-minted-001"]
                    },
                }
            ]
        }
    )
    assert len(refusals) == 1
    assert "handoff:entry-minted-001" in refusals[0]["message"]

    # Defined handoff:* in same patch's upsert_entries is permitted.
    assert (
        stage3_publish._check_patch_record_keys(
            {
                "upsert_entries": [{"id": "entry-minted-001", "kind": "clause"}],
                "upsert_records": [
                    {
                        "key": "FAM-8SX6BT",
                        "kind": "family",
                        "id": "FAM-8SX6BT",
                        "fields": {"members": ["INV-EXISTING", "handoff:entry-minted-001"]},
                    }
                ],
            }
        )
        == []
    )

    # Dedupe family members cleanly and log provenance.
    prov = ProvenanceLedger()
    deduped = stage3_publish._dedupe_family_members(
        {
            "key": "FAM-8SX6BT",
            "kind": "family",
            "id": "FAM-8SX6BT",
            "fields": {"members": ["INV-EXISTING", "INV-7K90B7", "INV-7K90B7"]},
        },
        prov,
    )
    assert deduped["fields"]["members"] == ["INV-EXISTING", "INV-7K90B7"]
    assert any(a["kind"] == "dedupe_family_members" for a in prov.deterministic_alignments)

    # Prompt states reached_family closes via upsert_history only.
    prompt = build_stage3_repair_prompt(
        stage_label="MQC INCREMENTAL REPAIR",
        round_num=1,
        payload={"problems": findings, "affected": affected, "context": {}},
    )
    assert "reached_family" in prompt and "upsert_history" in prompt and "handoff:*" in prompt


def test_family_because_truthiness_strip_and_got_helper(tmp_path: Path) -> None:
    """Truthiness check for non-because row kinds, falsy strip on emit, got=... helper, and prompt parity."""
    # 1. Prompt parity: families prompt includes FamilyRow-derived no-because guidance.
    assert FAMILY_NO_BECAUSE_NOTE
    prompt = build_stage2b_prompt(
        "families",
        [{"id": "FAM-0TR1G5", "family": {"id": "FAM-0TR1G5", "members": ["INV-MNRPTE"]}}],
        StagePromptContext(leaf_id="261112-BUG-L86", task_doc_ref="t/86.json"),
    )
    assert FAMILY_NO_BECAUSE_NOTE in prompt

    # 2. FAM-0TR1G5 with because: [] is accepted (truthiness, matching AR handoff.py/authoring_rows.py).
    fam_item = {"id": "FAM-0TR1G5", "family": {"id": "FAM-0TR1G5", "members": ["INV-MNRPTE"]}}
    ans_empty = {
        "id": "FAM-0TR1G5",
        "disposition": "no_impact",
        "reasoning": "Member INV-MNRPTE checked; family guarantee unchanged.",
        "records": [],
        "history_row": {
            "subject": "FAM-0TR1G5",
            "disposition": "no_impact",
            "examined": ["INV-MNRPTE"],
            "because": [],
            "reason": "Family guarantee unchanged.",
        },
    }
    assert stage2_relations._validate_family_reply(fam_item, ans_empty) is None

    # 3. Non-empty because on FAM-0TR1G5 is refused with got because=[...].
    ans_nonempty = {
        **ans_empty,
        "history_row": {**ans_empty["history_row"], "because": ["prose explanation"]},
    }
    err_nonempty = stage2_relations._validate_family_reply(fam_item, ans_nonempty)
    assert err_nonempty is not None
    assert "carries no 'because'" in err_nonempty
    assert '(got because=["prose explanation"])' in err_nonempty

    # 4. _run_families strips falsy because: [] cleanly on emit & passes AR read_handoff_shapes dry run.
    cfg = _make_cfg(tmp_path)
    draft = HandoffDraft()
    prov = ProvenanceLedger()
    backend = _ScriptedBackend(replies=[{"items": [ans_empty]}])
    client = BatchModelClient(backend=backend, system_prompt="sys")
    stage2_relations._run_families(
        Stage2BInputs(
            cfg=cfg,
            stage0=_make_stage0(),
            bundle={
                "obligations": {
                    "worklistItems": [
                        {
                            "kind": "reached_family",
                            "subject": "FAM-0TR1G5",
                            "facts": {"members": ["INV-MNRPTE"]},
                        }
                    ]
                }
            },
            client=client,
            draft=draft,
            provenance=prov,
            invariant_outcomes={},
            same_file_flagged=set(),
            family_outcomes={},
            dependent_outcomes={},
            generic_outcomes={},
        )
    )
    assert len(draft.history) == 1
    assert "because" not in draft.history[0]
    _, shape_problems = ar_handoff.read_handoff_shapes({"history": draft.history})
    assert shape_problems == []

    # 5. stage3_publish._check_patch_because_errors parity + normalize_history_row_for_handoff strip.
    patch_falsy = {
        "upsert_history": [
            {
                "subject": "FAM-0TR1G5",
                "disposition": "no_impact",
                "examined": ["INV-MNRPTE"],
                "because": [],
                "reason": "Unchanged.",
            }
        ]
    }
    assert stage3_publish._check_patch_because_errors(patch_falsy) == []
    norm = normalize_history_row_for_handoff(patch_falsy["upsert_history"][0])
    assert "because" not in norm

    patch_bad = {
        "upsert_history": [
            {
                "subject": "FAM-0TR1G5",
                "disposition": "no_impact",
                "examined": ["INV-MNRPTE"],
                "because": ["prose"],
                "reason": "Unchanged.",
            },
            {
                "subject": "INV-MNRPTE",
                "disposition": "changed",
                "effect": "strengthen",
                "because": [],
                "reason": "Changed.",
            },
        ]
    }
    bad_errs = stage3_publish._check_patch_because_errors(patch_bad)
    assert len(bad_errs) == 2
    assert '(got because=["prose"])' in bad_errs[0]["message"]
    assert bad_errs[1]["subject"] == "INV-MNRPTE"
