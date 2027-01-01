"""Real-bundle unit & integration tests for Stage 3 FAM-* repair and Stage 2B incremental preservation."""

from __future__ import annotations

import json
from dataclasses import replace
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
    StagePromptContext,
    build_stage2b_prompt,
)
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2 import (
    family_history as stage2_family_history,
)
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    Stage2Inputs,
    Stage2Result,
    exec_stage2_batch,
)
from agents_remember.application.curation_pipeline.stage2.relations import run_stage2b
from agents_remember.application.curation_pipeline.stage3 import publish as stage3_publish
from agents_remember.application.curation_pipeline.stage3.publish import Stage3Inputs
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleRequest,
    build_for_request,
)
from agents_remember.application.knowledge_write_route import WriteSubmission, leaf_write_report
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.worktrees.worktree_contract import load_contract
from curation_pipeline_test_support import (
    _git_fixture,
    _make_cfg,
    _make_stage0,
    _real_bundle_fixture,
    _ScriptedBackend,
    _StubBridge,
)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canonical_text(payload), encoding="utf-8")


def _write_leaf_history(
    memory_root: Path,
    leaf_id: str,
    rows: list[dict[str, Any]],
    *,
    closed: bool = False,
    attempt: int | None = None,
) -> None:
    doc: dict[str, Any] = {
        "schema": "ar-history/v1",
        "leaf": leaf_id,
        "closed": closed,
        "rows": rows,
    }
    filename = f"{leaf_id}.json" if attempt is None else f"{leaf_id}-attempt-{attempt}.json"
    if attempt is not None:
        doc["attempt"] = attempt
    _write_json(memory_root / "knowledge" / "history" / filename, doc)


def _setup_real_leaf_world(
    base_dir: Path, *, with_extra_families: bool = False
) -> tuple[Path, Path, Path, Any]:
    """Create a real git code+memory fixture where FAM-AAAAAA starts with [INV-AAAAAA, INV-BBBBBB]."""
    code, mem, code_base, _ = _real_bundle_fixture(base_dir)
    origin = {"task": "261210-GCP-L1"}
    _write_json(
        mem / "knowledge" / "invariants" / "INV-BBBBBB-depart.json",
        {
            "schema": "ar-invariant/v1",
            "id": "INV-BBBBBB",
            "revision": 1,
            "status": "accepted",
            "statement": "Departing sibling invariant in gate family.",
            "applicability": "Always.",
            "conditions": [],
            "exclusions": [],
            "supersedes": [],
            "admission": "legacy-unassessed",
            "origin": origin,
        },
    )
    fam_a_path = mem / "knowledge" / "families" / "FAM-AAAAAA-group.json"
    fam_a = json.loads(fam_a_path.read_text(encoding="utf-8"))
    fam_a["members"] = ["INV-AAAAAA", "INV-BBBBBB"]
    _write_json(fam_a_path, fam_a)
    if with_extra_families:
        for fid, title, guar in (
            ("FAM-BBBBBB", "Closed guarantee-changed family", "Original closed guarantee B."),
            ("FAM-CCCCCC", "Closed member-only family", "Unchanged closed guarantee C."),
        ):
            _write_json(
                mem / "knowledge" / "families" / f"{fid}-extra.json",
                {
                    "schema": "ar-family/v1",
                    "id": fid,
                    "revision": 1,
                    "status": "accepted",
                    "title": title,
                    "guarantee": guar,
                    "members": ["INV-AAAAAA"],
                    "routes": ["pkg"],
                    "admission": "legacy-unassessed",
                    "origin": origin,
                },
            )
    _git_fixture(mem, "add", "-A")
    _git_fixture(
        mem, "commit", "-q", "-m", f"seed multi-member families\n\nCode-Commit: {code_base}"
    )
    mem_base = _git_fixture(mem, "rev-parse", "HEAD")

    coord = base_dir / "coord"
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
        f"  worktree_group: {base_dir}\n  leaf_id: 261210-GCP-L3\n"
        f"code:\n  repo_path: {code}\n  source_branch: main\n  work_branch: main\n"
        f"  base_commit: {code_base}\n  worktree: {code}\nlifecycle:\n  id: lf\n"
        f"memory:\n  mode: external\n  repo_path: {mem}\n  source_branch: main\n"
        f"  work_branch: main\n  base_commit: {mem_base}\n  worktree: {mem}\n"
        f"  ledger: {mem / 'memory.md'}\nhuman_review:\n  status: pending-review\n"
        "  approved_for_commit: no\ncloseout:\n  status: not-started\n---\n",
        encoding="utf-8",
    )
    return code, mem, contract_path, load_contract(contract_path)


def _build_real_bundle(contract_path: Path) -> dict[str, Any]:
    bundle = dict(build_for_request(BundleRequest(contract_path=contract_path))[0].document)
    assert bundle["state"] == "complete", bundle
    # Pin real bundle contract: CORE_PROJECTED_KINDS omits reached_family from obligations.worklistItems.
    wl_items = bundle.get("obligations", {}).get("worklistItems", [])
    assert not any(w.get("kind") == "reached_family" for w in wl_items), wl_items
    return bundle


def _assert_stage2b_validation_rules(inc_item: dict[str, Any]) -> None:
    for bad_disp in ("no_impact", "assigned", "rerouted"):
        err_down = stage2_relations._validate_family_reply(
            inc_item,
            {
                "id": "FAM-AAAAAA",
                "disposition": bad_disp,
                "records": [],
                "history_row": {
                    "subject": "FAM-AAAAAA",
                    "disposition": bad_disp,
                    "examined": ["INV-AAAAAA", "INV-BBBBBB"],
                    "reason": "Attempted downgrade.",
                },
            },
        )
        assert err_down is not None and "prior_changed_family_cannot_downgrade" in err_down

    err_eff = stage2_relations._validate_family_reply(
        inc_item,
        {
            "id": "FAM-AAAAAA",
            "disposition": "changed",
            "records": [],
            "history_row": {
                "subject": "FAM-AAAAAA",
                "disposition": "changed",
                "effect": "clarify",
                "examined": ["INV-AAAAAA", "INV-BBBBBB"],
                "reason": "Wrong effect on restatement.",
            },
        },
    )
    assert err_eff is not None and "prior_changed_family_effect_mismatch" in err_eff

    # Missing departed base member INV-BBBBBB is refused.
    err_dep = stage2_relations._validate_family_reply(
        inc_item,
        {
            "id": "FAM-AAAAAA",
            "disposition": "changed",
            "records": [],
            "history_row": {
                "subject": "FAM-AAAAAA",
                "disposition": "changed",
                "effect": "strengthen",
                "examined": ["INV-AAAAAA"],
                "reason": "Omitted departed member.",
            },
        },
    )
    assert err_dep is not None and "incomplete_family_examined" in err_dep

    # Verified history-only restatement carrying original effect and full base-union-candidate members passes!
    assert (
        stage2_relations._validate_family_reply(
            inc_item,
            {
                "id": "FAM-AAAAAA",
                "disposition": "changed",
                "records": [],
                "history_row": {
                    "subject": "FAM-AAAAAA",
                    "disposition": "changed",
                    "effect": "strengthen",
                    "examined": ["INV-AAAAAA", "INV-BBBBBB"],
                    "reason": "Unchanged restatement.",
                },
            },
        )
        is None
    )

    # Legacy/incomplete prior or missing stored_revision fails closed (requires a FAM-* record).
    for bad_item in (
        {
            **inc_item,
            "prior_leaf_changed_row": {
                "disposition": "changed",
                "effect": None,
                "revision": None,
                "examined": ["INV-AAAAAA", "INV-BBBBBB"],
            },
        },
        {
            **inc_item,
            "prior_leaf_changed_row": {
                "disposition": "changed",
                "effect": "strengthen",
                "revision": None,
                "examined": ["INV-AAAAAA", "INV-BBBBBB"],
            },
        },
        {
            **{k: v for k, v in inc_item.items() if k != "stored_revision"},
            "family": {k: v for k, v in inc_item.get("family", {}).items() if k != "revision"},
            "facts": {k: v for k, v in inc_item.get("facts", {}).items() if k != "revision"},
        },
    ):
        err_leg = stage2_relations._validate_family_reply(
            bad_item,
            {
                "id": "FAM-AAAAAA",
                "disposition": "changed",
                "records": [],
                "history_row": {
                    "subject": "FAM-AAAAAA",
                    "disposition": "changed",
                    "effect": "strengthen",
                    "examined": ["INV-AAAAAA", "INV-BBBBBB"],
                    "reason": "Attempted fail-open restatement.",
                },
            },
        )
        assert err_leg is not None and "changed_family_requires_record" in err_leg

    # C-05: id-less, empty, or wrong-kind records do NOT satisfy check_changed_family_record.
    second_item = {**inc_item, "required_members": ["INV-AAAAAA", "INV-BBBBBB", "INV-CCCCCC"]}
    for bad_rec in (
        {},
        {"key": "FAM-AAAAAA", "kind": "family", "fields": {"guarantee": "Missing id."}},
        {"id": "FAM-AAAAAA", "kind": "invariant", "fields": {"guarantee": "Wrong kind."}},
    ):
        err_id = stage2_relations._validate_family_reply(
            second_item,
            {
                "id": "FAM-AAAAAA",
                "disposition": "changed",
                "records": [bad_rec],
                "history_row": {
                    "subject": "FAM-AAAAAA",
                    "disposition": "changed",
                    "effect": "strengthen",
                    "examined": ["INV-AAAAAA", "INV-BBBBBB", "INV-CCCCCC"],
                    "reason": "Bad record shape.",
                },
            },
        )
        assert err_id is not None and "changed_family_requires_record" in err_id

    # C-05: a newly added stored INV-* member proposed in recs[].fields.members must be in examined[].
    err_new_m = stage2_relations._validate_family_reply(
        inc_item,
        {
            "id": "FAM-AAAAAA",
            "disposition": "changed",
            "records": [
                {
                    "id": "FAM-AAAAAA",
                    "key": "FAM-AAAAAA",
                    "kind": "family",
                    "fields": {
                        "guarantee": "Adds INV-CCCCCC.",
                        "members": ["INV-AAAAAA", "INV-BBBBBB", "INV-CCCCCC"],
                    },
                    "keep": ["title", "routes", "admission"],
                }
            ],
            "history_row": {
                "subject": "FAM-AAAAAA",
                "disposition": "changed",
                "effect": "strengthen",
                "examined": ["INV-AAAAAA", "INV-BBBBBB"],
                "reason": "Forgot newly added member in examined.",
            },
        },
    )
    assert err_new_m is not None and "incomplete_family_examined" in err_new_m
    assert "INV-CCCCCC" in err_new_m

    # Genuine second change (new member INV-CCCCCC) STILL requires a FAM-* record + full examined[].
    err_no_rec = stage2_relations._validate_family_reply(
        second_item,
        {
            "id": "FAM-AAAAAA",
            "disposition": "changed",
            "records": [],
            "history_row": {
                "subject": "FAM-AAAAAA",
                "disposition": "changed",
                "effect": "strengthen",
                "examined": ["INV-AAAAAA", "INV-BBBBBB", "INV-CCCCCC"],
                "reason": "Second change without record.",
            },
        },
    )
    assert err_no_rec is not None and "changed_family_requires_record" in err_no_rec
    assert (
        stage2_relations._validate_family_reply(
            second_item,
            {
                "id": "FAM-AAAAAA",
                "disposition": "changed",
                "records": [
                    {
                        "id": "FAM-AAAAAA",
                        "key": "FAM-AAAAAA",
                        "kind": "family",
                        "fields": {"guarantee": "Updated second guarantee."},
                        "keep": ["title", "members", "routes", "admission"],
                    }
                ],
                "history_row": {
                    "subject": "FAM-AAAAAA",
                    "disposition": "changed",
                    "effect": "weaken",
                    "examined": ["INV-AAAAAA", "INV-BBBBBB", "INV-CCCCCC"],
                    "reason": "Genuine second family change with record.",
                },
            },
        )
        is None
    )


def test_stage2b_incremental_family_preservation_and_scratch_isolation(tmp_path: Path) -> None:
    """Part 3: Real build_for_request bundle drives Stage 2B open/closed preservation, departed baseMembers & scratch isolation."""
    code, mem, contract_path, _ = _setup_real_leaf_world(
        tmp_path / "real_world", with_extra_families=True
    )
    live_main = tmp_path / "live_main_decoy"
    # Touch pkg/gate.py so INV-AAAAAA (and its 3 families) are reached by the real worklist.
    (code / "pkg" / "gate.py").write_text(
        "def check_gate(x):\n    return x >= 1\n\n\ndef gone_helper():\n    return 1\n",
        encoding="utf-8",
    )
    # Candidate K_C edits: FAM-AAAAAA strengthens guarantee and drops INV-BBBBBB (departed member!);
    # FAM-BBBBBB strengthens guarantee (closed attempt); FAM-CCCCCC stays unchanged (closed attempt).
    fam_a_p = mem / "knowledge" / "families" / "FAM-AAAAAA-group.json"
    fam_a = json.loads(fam_a_p.read_text(encoding="utf-8"))
    fam_a.update(guarantee="Gate strictly enforces x >= 1.", members=["INV-AAAAAA"], revision=2)
    _write_json(fam_a_p, fam_a)

    fam_b_p = mem / "knowledge" / "families" / "FAM-BBBBBB-extra.json"
    fam_b = json.loads(fam_b_p.read_text(encoding="utf-8"))
    fam_b.update(guarantee="Updated closed guarantee B.", revision=2)
    _write_json(fam_b_p, fam_b)

    # Decoy history on a separate live root must never be read.
    _write_leaf_history(
        live_main,
        "261210-GCP-L3",
        [
            {
                "id": "ROW-D00001",
                "subject": "FAM-DDDDDD",
                "disposition": "changed",
                "effect": "weaken",
                "revision": 9,
                "items": [],
                "examined": [{"id": "INV-AAAAAA", "revision": 1}],
                "reason": "Decoy root.",
            }
        ],
        closed=False,
    )
    # Attempt 1 (closed): FAM-BBBBBB (guarantee changed vs K_B) + FAM-CCCCCC (guarantee NOT changed vs K_B).
    _write_leaf_history(
        mem,
        "261210-GCP-L3",
        [
            {
                "id": "ROW-B00001",
                "subject": "FAM-BBBBBB",
                "disposition": "changed",
                "effect": "clarify",
                "revision": 2,
                "items": [],
                "examined": [{"id": "INV-AAAAAA", "revision": 1}],
                "reason": "Closed attempt changed FAM-BBBBBB.",
            },
            {
                "id": "ROW-C00001",
                "subject": "FAM-CCCCCC",
                "disposition": "changed",
                "effect": "clarify",
                "revision": 1,
                "items": [],
                "examined": [{"id": "INV-AAAAAA", "revision": 1}],
                "reason": "Closed attempt on unchanged FAM-CCCCCC.",
            },
        ],
        closed=True,
    )
    # Attempt 2 (open): FAM-AAAAAA changed with full examined=[INV-AAAAAA, INV-BBBBBB].
    _write_leaf_history(
        mem,
        "261210-GCP-L3",
        [
            {
                "id": "ROW-A00002",
                "subject": "FAM-AAAAAA",
                "disposition": "changed",
                "effect": "strengthen",
                "revision": 2,
                "items": [],
                "examined": [
                    {"id": "INV-AAAAAA", "revision": 1},
                    {"id": "INV-BBBBBB", "revision": 1},
                ],
                "reason": "Open attempt changed FAM-AAAAAA.",
            }
        ],
        closed=False,
        attempt=2,
    )

    bundle = _build_real_bundle(contract_path)
    fam_cat = bundle["familyCatalog"]
    assert fam_cat["FAM-AAAAAA"]["members"] == ["INV-AAAAAA"]
    assert fam_cat["FAM-AAAAAA"]["baseMembers"] == ["INV-AAAAAA", "INV-BBBBBB"]
    assert "guarantee-changed" in fam_cat["FAM-BBBBBB"]["reachedBy"]
    assert "guarantee-changed" not in fam_cat["FAM-CCCCCC"]["reachedBy"]

    cfg = replace(
        _make_cfg(tmp_path / "cfg"), code_root=code, memory_root=mem, contract_path=contract_path
    )
    s0 = _make_stage0(bundle=bundle)
    res, draft, prov = Stage2Result(), HandoffDraft(), ProvenanceLedger()
    be = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": "FAM-AAAAAA",
                        "disposition": "changed",
                        "records": [],
                        "history_row": {
                            "subject": "FAM-AAAAAA",
                            "disposition": "changed",
                            "effect": "strengthen",
                            "examined": ["INV-AAAAAA", "INV-BBBBBB"],
                            "reason": "Restating open changed FAM-AAAAAA without revision churn.",
                        },
                    },
                    {
                        "id": "FAM-BBBBBB",
                        "disposition": "changed",
                        "records": [],
                        "history_row": {
                            "subject": "FAM-BBBBBB",
                            "disposition": "changed",
                            "effect": "clarify",
                            "examined": ["INV-AAAAAA"],
                            "reason": "Restating closed guarantee-changed FAM-BBBBBB.",
                        },
                    },
                    {
                        "id": "FAM-CCCCCC",
                        "disposition": "no_impact",
                        "records": [],
                        "history_row": {
                            "subject": "FAM-CCCCCC",
                            "disposition": "no_impact",
                            "examined": ["INV-AAAAAA"],
                            "reason": "Closed non-guarantee-changed family admits no_impact.",
                        },
                    },
                    {
                        "id": "membership:INV-BBBBBB",
                        "disposition": "no_family",
                        "records": [],
                        "history_row": {
                            "subject": "membership:INV-BBBBBB",
                            "disposition": "no_family",
                            "reason": "Departed invariant stays standalone.",
                        },
                    },
                ]
            }
        ]
    )
    inp = Stage2Inputs(
        cfg=cfg,
        stage0=s0,
        bundle=bundle,
        client=BatchModelClient(backend=be, system_prompt="sys"),
        draft=draft,
        provenance=prov,
    )
    items = stage2_relations._collect_family_items(inp, res, bundle["obligations"]["worklistItems"])
    by_id = {it["id"]: it for it in items}
    assert "FAM-DDDDDD" not in by_id
    inc_item, closed_gc_item, closed_plain_item = (
        by_id["FAM-AAAAAA"],
        by_id["FAM-BBBBBB"],
        by_id["FAM-CCCCCC"],
    )
    assert inc_item["required_members"] == ["INV-AAAAAA", "INV-BBBBBB"]
    assert inc_item["stored_revision"] == 2
    assert inc_item["prior_leaf_changed_row"] == {
        "disposition": "changed",
        "effect": "strengthen",
        "revision": 2,
        "examined": ["INV-AAAAAA", "INV-BBBBBB"],
    }
    # Real familyCatalog["FAM-BBBBBB"]["reachedBy"] contains "guarantee-changed" -> closed prior row re-read fires!
    assert closed_gc_item["prior_leaf_changed_row"]["effect"] == "clarify"
    # FAM-CCCCCC lacks "guarantee-changed" -> closed prior row ignored!
    assert "prior_leaf_changed_row" not in closed_plain_item

    _assert_stage2b_validation_rules(inc_item)

    pctx = StagePromptContext(leaf_id="261210-GCP-L3", task_doc_ref="t/03.json")
    assert "prior_leaf_changed_row" in build_stage2b_prompt("families", [inc_item], pctx)
    run_stage2b(inp, res, pctx, exec_stage2_batch)
    assert draft.records == []
    h_by_s = {h["subject"]: h for h in draft.history}
    assert h_by_s["FAM-AAAAAA"]["disposition"] == "changed"
    assert h_by_s["FAM-AAAAAA"]["effect"] == "strengthen"
    assert h_by_s["FAM-AAAAAA"]["examined"] == ["INV-AAAAAA", "INV-BBBBBB"]
    assert h_by_s["FAM-BBBBBB"]["disposition"] == "changed"
    assert h_by_s["FAM-CCCCCC"]["disposition"] == "no_impact"
    _assert_fold_supersede_and_dual_guarantee_sources(tmp_path)


def _assert_fold_supersede_and_dual_guarantee_sources(tmp_path: Path) -> None:
    # C-03: latest governing row folding clears an earlier changed row if a later open row supersedes it,
    # and bundle_guarantee_changed_families collects from both familyCatalog and obligations.worklistItems.
    fold_mem = tmp_path / "fold_supersede"
    _write_leaf_history(
        fold_mem,
        "261210-GCP-L3",
        [
            {
                "id": "ROW-F00001",
                "subject": "FAM-BBBBBB",
                "disposition": "changed",
                "effect": "clarify",
                "revision": 2,
                "items": [],
                "examined": [{"id": "INV-AAAAAA", "revision": 1}],
                "reason": "Attempt 1 closed changed.",
            }
        ],
        closed=True,
    )
    _write_leaf_history(
        fold_mem,
        "261210-GCP-L3",
        [
            {
                "id": "ROW-F00002",
                "subject": "FAM-BBBBBB",
                "disposition": "no_impact",
                "items": [],
                "examined": [{"id": "INV-AAAAAA", "revision": 1}],
                "reason": "Attempt 2 later open governing row.",
            }
        ],
        closed=False,
        attempt=2,
    )
    assert (
        stage2_family_history.load_prior_leaf_changed_families(
            fold_mem, "261210-GCP-L3", guarantee_changed_fids=frozenset({"FAM-BBBBBB"})
        )
        == {}
    )
    assert stage2_family_history.bundle_guarantee_changed_families(
        {
            "familyCatalog": {
                "FAM-CAT001": {"id": "FAM-CAT001", "reachedBy": ["guarantee-changed"]}
            },
            "obligations": {
                "worklistItems": [
                    {
                        "kind": "reached_family",
                        "subject": "FAM-WL0001",
                        "facts": {"reachedBy": ["guarantee-changed"]},
                    }
                ]
            },
        }
    ) == frozenset({"FAM-CAT001", "FAM-WL0001"})


def _assert_carry_forward_negative_guards(
    ctx_real: Stage3Inputs, stored_fams: dict[str, Any], prior_fams: dict[str, Any]
) -> None:
    base_row = {
        "subject": "FAM-AAAAAA",
        "disposition": "changed",
        "effect": "strengthen",
        "examined": [],
    }
    neg_cases: list[tuple[str, dict[str, Any], dict[str, Any], list[dict[str, Any]]]] = [
        (
            "no_impact_empty",
            {"upsert_history": [{**base_row, "disposition": "no_impact"}]},
            stored_fams,
            [],
        ),
        (
            "wrong_effect",
            {"upsert_history": [{**base_row, "effect": "clarify"}]},
            stored_fams,
            [],
        ),
        (
            "missing_new_member",
            {"upsert_history": [dict(base_row)]},
            {
                "FAM-AAAAAA": {
                    **stored_fams["FAM-AAAAAA"],
                    "required_members": ["INV-AAAAAA", "INV-BBBBBB", "INV-CCCCCC"],
                }
            },
            [],
        ),
        (
            "family_record_mutated",
            {
                "upsert_records": [
                    {"id": "FAM-AAAAAA", "kind": "family", "fields": {"guarantee": "x"}}
                ],
                "upsert_history": [dict(base_row)],
            },
            stored_fams,
            [],
        ),
        (
            "member_record_mutated_in_draft",
            {"upsert_history": [dict(base_row)]},
            stored_fams,
            [{"id": "INV-AAAAAA", "kind": "invariant", "fields": {"statement": "Updated."}}],
        ),
        (
            "member_record_mutated_in_bound_patch",
            {
                "upsert_records": [
                    {"id": "INV-AAAAAA", "kind": "invariant", "fields": {"statement": "Patch."}}
                ],
                "upsert_history": [dict(base_row)],
            },
            stored_fams,
            [],
        ),
    ]
    # C-02: draft.history holds the Stage 2B FAM-AAAAAA row (examined == expected) in EVERY negative test,
    # proving prev_draft never short-circuits past mutated_invs or stored member revision drift.
    stage2b_fam_hist = [
        {
            "subject": "FAM-AAAAAA",
            "disposition": "no_impact",
            "examined": ["INV-AAAAAA", "INV-BBBBBB"],
            "reason": "Stage 2B row present during Stage 3 repair.",
        }
    ]
    for label, bound_case, sf_case, draft_recs in neg_cases:
        ctx_neg = Stage3Inputs(
            cfg=ctx_real.cfg,
            stage0=ctx_real.stage0,
            stage1=ctx_real.stage1,
            stage2=Stage2Result(),
            bridge=ctx_real.bridge,
            client=BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys"),
            draft=HandoffDraft(records=draft_recs, history=[dict(stage2b_fam_hist[0])]),
            provenance=ProvenanceLedger(),
        )
        stage3_publish._carry_forward_restated_family_examined(
            ctx_neg, bound_case, sf_case, prior_fams
        )
        assert bound_case["upsert_history"][0]["examined"] == [], f"unexpected carry: {label}"

    # C-02: stored member invariant revision drift on disk blocks carry-forward even with Stage 2B draft row.
    inv_p = ctx_real.cfg.memory_root / "knowledge" / "invariants" / "INV-AAAAAA-rule.json"
    if not inv_p.is_file():
        inv_p = next(
            (ctx_real.cfg.memory_root / "knowledge" / "invariants").glob("INV-AAAAAA-*.json")
        )
    inv_orig = inv_p.read_text(encoding="utf-8")
    inv_doc = json.loads(inv_orig)
    inv_doc["revision"] = 2
    _write_json(inv_p, inv_doc)
    bound_mrev = {"upsert_history": [dict(base_row)]}
    stage3_publish._carry_forward_restated_family_examined(
        ctx_real, bound_mrev, stored_fams, prior_fams
    )
    assert bound_mrev["upsert_history"][0]["examined"] == []
    inv_p.write_text(inv_orig, encoding="utf-8")

    # Stored family revision bump blocks carry-forward.
    fam_p = ctx_real.cfg.memory_root / "knowledge" / "families" / "FAM-AAAAAA-group.json"
    fam_doc = json.loads(fam_p.read_text(encoding="utf-8"))
    fam_doc["revision"] = 3
    _write_json(fam_p, fam_doc)
    bound_rev = {"upsert_history": [dict(base_row)]}
    stage3_publish._carry_forward_restated_family_examined(
        ctx_real, bound_rev, stored_fams, prior_fams
    )
    assert bound_rev["upsert_history"][0]["examined"] == []


def test_stage3_writer_repair_family_enrichment_carry_forward_and_real_writer(
    tmp_path: Path,
) -> None:
    """Part 2: Real build_for_request bundle + real leaf_write_report hidden-change refusal -> Stage 3 repair + departed baseMembers carry-forward."""
    code, mem, contract_path, contract = _setup_real_leaf_world(tmp_path / "real_stage3")
    # Attempt 1 via real writer: strengthen FAM-AAAAAA guarantee AND remove INV-BBBBBB (departed member!).
    att1 = leaf_write_report(
        contract,
        WriteSubmission(
            document={
                "entries": [],
                "records": [
                    {
                        "key": "FAM-AAAAAA",
                        "kind": "family",
                        "id": "FAM-AAAAAA",
                        "fields": {
                            "guarantee": "Gate strictly enforces x >= 1.",
                            "members": ["INV-AAAAAA"],
                        },
                        "keep": ["title", "routes", "admission"],
                    }
                ],
                "history": [
                    {
                        "subject": "FAM-AAAAAA",
                        "disposition": "changed",
                        "effect": "strengthen",
                        "examined": ["INV-AAAAAA", "INV-BBBBBB"],
                        "reason": "Attempt 1 strengthened gate family and dropped INV-BBBBBB.",
                    }
                ],
            },
            handoff_path="att1.json",
            authorization_ref="261210-GCP-L3",
            commit=True,
        ),
    )
    assert not isinstance(att1, str) and att1.state == "written", att1

    # Compute the REAL bundle from the updated candidate memory (zero fabricated reached_family items).
    bundle = _build_real_bundle(contract_path)
    fam_cat = bundle["familyCatalog"]
    assert fam_cat["FAM-AAAAAA"]["members"] == ["INV-AAAAAA"]
    assert fam_cat["FAM-AAAAAA"]["baseMembers"] == ["INV-AAAAAA", "INV-BBBBBB"]
    assert "guarantee-changed" in fam_cat["FAM-AAAAAA"]["reachedBy"]

    class _RealWriterBridge(_StubBridge):
        def write_handoff(self, handoff_path: Path, *, commit: bool) -> dict[str, Any]:
            doc = json.loads(handoff_path.read_text(encoding="utf-8"))
            rep = leaf_write_report(
                contract,
                WriteSubmission(
                    document=doc,
                    handoff_path=str(handoff_path),
                    authorization_ref="261210-GCP-L3",
                    commit=commit,
                ),
            )
            assert not isinstance(rep, str), rep
            out = rep.to_document()
            out["ok"] = rep.state in ("planned", "written")
            return out

    cfg = replace(
        _make_cfg(tmp_path / "cfg"), code_root=code, memory_root=mem, contract_path=contract_path
    )
    be = _ScriptedBackend(
        replies=[
            {
                "upsert_history": [
                    {
                        "subject": "FAM-AAAAAA",
                        "disposition": "changed",
                        "effect": "strengthen",
                        "examined": [],
                        "reason": "Restating prior changed family row after writer refusal.",
                    }
                ]
            }
        ]
    )
    draft, prov = HandoffDraft(), ProvenanceLedger()
    register_emitted(
        draft,
        prov,
        EmittedBatch(
            history_rows=[
                {
                    "subject": "FAM-AAAAAA",
                    "disposition": "no_impact",
                    "examined": ["INV-AAAAAA", "INV-BBBBBB"],
                    "reason": "Accidental downgrade on Attempt 2.",
                }
            ]
        ),
        CallOrigin("call-s2b", "stage2b_families", "sha-s2b"),
    )
    ctx = Stage3Inputs(
        cfg=cfg,
        stage0=_make_stage0(bundle=bundle),
        stage1=Stage1Result(post_stage1_bundle=bundle),
        stage2=Stage2Result(),
        bridge=cast(Any, _RealWriterBridge(memory_root=mem, code_root=code)),
        client=BatchModelClient(backend=be, system_prompt="sys"),
        draft=draft,
        provenance=prov,
        prior_logged_call_ids=frozenset({"call-s2b"}),
    )
    # Verify _select_writer_repair_context captures departed base member from real familyCatalog.baseMembers.
    _, stored_fams, prior_fams = stage3_publish._select_writer_repair_context(
        ctx,
        [
            {
                "code": "R15.1",
                "where_section": "history",
                "target_id": "FAM-AAAAAA",
                "message": "hidden change",
            }
        ],
    )
    assert stored_fams["FAM-AAAAAA"]["members"] == ["INV-AAAAAA"]
    assert stored_fams["FAM-AAAAAA"]["required_members"] == ["INV-AAAAAA", "INV-BBBBBB"]
    assert prior_fams["FAM-AAAAAA"]["effect"] == "strengthen"

    # Full real-writer repair cycle: initial no_impact refused -> repair prompt enriched -> carry-forward restores
    # [INV-AAAAAA, INV-BBBBBB] incl. departed member -> real leaf_write_report(commit=True) succeeds!
    stage3_publish._commit_with_bounded_repair(ctx)
    assert ctx.result.writer_repair_rounds == 1
    assert ctx.result.commit["state"] == "written"
    repair_prompt = be.requests[0].user_prompt
    assert "stored_families" in repair_prompt and "prior_leaf_changed_rows" in repair_prompt
    assert '"required_members":["INV-AAAAAA","INV-BBBBBB"]' in repair_prompt
    assert '"effect":"strengthen"' in repair_prompt and "_examined_revisions" not in repair_prompt
    assert draft.records == []
    assert draft.history[0]["examined"] == ["INV-AAAAAA", "INV-BBBBBB"]
    assert any(
        a.get("kind") == "carry_forward_family_examined" and a.get("subject") == "FAM-AAAAAA"
        for a in prov.deterministic_alignments
    )

    # Verify INV-3ETQAF: empty examined on non-empty family with no_impact is STILL refused by real writer.
    refused_empty = leaf_write_report(
        contract,
        WriteSubmission(
            document={
                "entries": [],
                "records": [],
                "history": [
                    {
                        "subject": "FAM-AAAAAA",
                        "disposition": "no_impact",
                        "examined": [],
                        "reason": "Empty examined.",
                    }
                ],
            },
            handoff_path="empty.json",
            authorization_ref="261210-GCP-L3",
            commit=True,
        ),
    )
    assert not isinstance(refused_empty, str) and refused_empty.state == "refused"

    # Verify all negative carry-forward guards against real memory tree.
    _assert_carry_forward_negative_guards(ctx, stored_fams, prior_fams)
