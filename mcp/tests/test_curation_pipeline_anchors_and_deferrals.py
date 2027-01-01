"""Unit and E2E tests for prior-pass anchor projection, duplicate-row merging, and due deferrals."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.draft import HandoffDraft, ProvenanceLedger
from agents_remember.application.curation_pipeline.prompts import (
    StagePromptContext,
    build_stage2b_prompt,
)
from agents_remember.application.curation_pipeline.stage2 import closure as stage2_closure
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.curation_pipeline.stage2 import knowledge as stage2_knowledge
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    Stage2Inputs,
    Stage2Result,
)
from agents_remember.application.curation_pipeline.stage2.relations import run_stage2b
from agents_remember.application.curation_pipeline.stage3 import rejudge_context as stage3_rctx
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleRequest,
    build_for_request,
)
from agents_remember.application.knowledge_gate.deferrals import deferral_gate_findings
from agents_remember.application.knowledge_gate.gate import GateTrees
from agents_remember.application.knowledge_gate.predicates import required_covers
from agents_remember.application.knowledge_writer.memory_state import Owner
from agents_remember.application.knowledge_writer.writer import WriteRequest, write_knowledge
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
from curation_pipeline_test_support import (
    INTEGRITY_LAYOUT,
    _make_cfg,
    _make_stage0,
    _ScriptedBackend,
    git_blob_oid,
    write_leaf_enclosure,
    write_text_files,
)
from knowledge_writer_test_support import commit_all
from test_knowledge_worklist import (
    DATA,
    DATA_V1,
    LINES,
    LINES_V1,
    ORIGIN,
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


def _setup_prior_pass_world(tmp_path: Path) -> tuple[World, str, str, list[str]]:
    world = _make_world(tmp_path / "w")
    new_guard_src = "def guard_extra(x):\n    return x > 0\n"
    candidate_code = world.code_commit({"pkg/new_guard.py": new_guard_src, REVIEW: REVIEW_V1})
    review_sc = json.loads((world.memory / f"onboarding/{REVIEW}.json").read_text(encoding="utf-8"))
    for rel in review_sc["realizes"]:
        if rel["id"] == "RLZ-A00001":
            rel["anchor"] = world.anchor(
                candidate_code, REVIEW, {"kind": "symbol", "name": "other"}
            )
    new_guard_sc = canonical_text(
        {
            "schema": "ar-onboarding-file/v1",
            "path": "pkg/new_guard.py",
            "references": {},
            "realizes": [
                {
                    "id": "RLZ-G00001",
                    "invariant": "INV-AAAAAA",
                    "role": "primary-authority",
                    "anchor": world.anchor(
                        candidate_code,
                        "pkg/new_guard.py",
                        {"kind": "symbol", "name": "guard_extra"},
                    ),
                    "rationale": "Added in prior pass.",
                }
            ],
        }
    )
    tests_sc = json.loads((world.memory / f"onboarding/{TESTS}.json").read_text(encoding="utf-8"))
    retired_ids = [
        p["id"] for p in tests_sc.get("proves") or () if p.get("invariant") == "INV-AAAAAA"
    ]
    tests_sc["proves"] = [
        p for p in tests_sc.get("proves") or () if p.get("invariant") != "INV-AAAAAA"
    ]
    assert retired_ids
    world.memory_commit(
        {
            f"onboarding/{REVIEW}.json": canonical_text(review_sc),
            f"onboarding/{TESTS}.json": canonical_text(tests_sc),
            "onboarding/pkg/new_guard.py.md": "# New Guard\n",
            "onboarding/pkg/new_guard.py.json": new_guard_sc,
        },
        candidate_code,
    )
    return world, candidate_code, new_guard_src, retired_ids


def _assert_stage2_and_stage3_cover_parity(
    root: Path, bundle: dict[str, Any], new_guard_src: str, gate_required: set[str] | frozenset[str]
) -> None:
    cfg = _make_cfg(root)
    s0 = _make_stage0(bundle=bundle, file_diffs={"pkg/new_guard.py": f"+{new_guard_src}"})
    s2_res = Stage2Result()
    raw_invs, owned_by_inv = stage2_knowledge._collect_invariant_rows(
        Stage2Inputs(cfg, s0, bundle, cast(Any, object()), HandoffDraft(), ProvenanceLedger()),
        s2_res,
    )
    assert gate_required <= owned_by_inv["INV-AAAAAA"]
    assert set(raw_invs["INV-AAAAAA"]["required_cover_ids"]) == gate_required
    assert "pkg/new_guard.py" in s2_res.linked_paths_by_inv["INV-AAAAAA"]

    ev = ("It holds.", {"pkg/new_guard.py": f"+{new_guard_src}"}, sorted(gate_required))
    ok_err = stage2_knowledge.validate_invariant_reply(
        {
            "id": "INV-AAAAAA",
            "disposition": "moved",
            "history_row": {
                "subject": "INV-AAAAAA",
                "disposition": "moved",
                "covers": [{"id": cid} for cid in sorted(gate_required)],
                "reason": "Covered prior-pass added, retired, and reanchored anchors.",
            },
        },
        ev,
        check_quotes=False,
        owned_entry_ids=owned_by_inv["INV-AAAAAA"],
    )
    assert ok_err is None
    miss_err = stage2_knowledge.validate_invariant_reply(
        {
            "id": "INV-AAAAAA",
            "disposition": "moved",
            "history_row": {
                "subject": "INV-AAAAAA",
                "disposition": "moved",
                "covers": [{"id": cid} for cid in sorted(gate_required - {"RLZ-G00001"})],
                "reason": "Omitted added entry.",
            },
        },
        ev,
        check_quotes=False,
        owned_entry_ids=owned_by_inv["INV-AAAAAA"],
    )
    assert (
        miss_err is not None and "missing_required_covers" in miss_err and "RLZ-G00001" in miss_err
    )
    r3_owned, r3_req = stage3_rctx.extract_bundle_cover_maps(bundle)
    assert gate_required <= set(r3_owned["INV-AAAAAA"])
    assert set(r3_req["INV-AAAAAA"]) == gate_required
    assert (
        gate_required <= stage2_dtos.collect_owned_entry_ids(bundle, HandoffDraft())["INV-AAAAAA"]
    )


def test_prior_pass_added_retired_reanchored_anchors_match_gate_predicates(
    tmp_path: Path,
) -> None:
    """Prior-pass added/retired/reanchored entries project into bundle ownership & required covers."""
    world, candidate_code, new_guard_src, retired_ids = _setup_prior_pass_world(tmp_path)
    wl = world.worklist(candidate_code)
    wl_inv_a = next(
        it
        for it in wl["items"]
        if it["kind"] == "touched_invariant" and it["subject"] == "INV-AAAAAA"
    )
    gate_required = required_covers(wl_inv_a)
    assert {"RLZ-G00001", "RLZ-A00001", *retired_ids} <= gate_required

    built, _ = build_for_request(
        BundleRequest(
            code_repository=world.code,
            base=world.code_base,
            candidate=candidate_code,
            memory_repository=world.memory,
            memory_base=world.memory_base,
            memory_candidate="HEAD",
            owner="261112-BUG-L120",
        )
    )
    bundle = dict(built.document)
    assert bundle["state"] == "complete"
    li = next(x for x in bundle["linkedItems"] if x["invariantId"] == "INV-AAAAAA")
    anchor_by_id = {a["entryId"]: a for a in li["anchors"]}
    assert anchor_by_id["RLZ-G00001"]["knowledgeChange"] == "added"
    assert anchor_by_id["RLZ-A00001"]["knowledgeChange"] == "reanchored"
    for rid in retired_ids:
        assert anchor_by_id[rid]["knowledgeChange"] == "retired"
    assert any(h["path"] == "pkg/new_guard.py" for h in li["hunks"])
    assert "knowledgeChanges" in li and "## Moved invariants (unique match)" not in built.markdown
    assert (
        set(stage2_closure.required_cover_ids(li["worklistItemKind"], li["anchors"], facts=li))
        == gate_required
    )
    _assert_stage2_and_stage3_cover_parity(tmp_path / "s2", bundle, new_guard_src, gate_required)


def test_duplicate_stale_and_touched_invariant_rows_merge_required_covers(tmp_path: Path) -> None:
    """Duplicate stale_invariant + touched_invariant rows for one INV-* merge all required covers."""
    stale_item = {
        "kind": "stale_invariant",
        "subject": "INV-AAAAAA",
        "facts": {
            "entries": [{"id": "RLZ-A00001", "path": "pkg/old.py", "class": "stale_at_base"}]
        },
    }
    touched_item = {
        "kind": "touched_invariant",
        "subject": "INV-AAAAAA",
        "facts": {
            "entries": [{"id": "RLZ-A00001", "path": "pkg/old.py", "class": "untouched"}],
            "added": [{"id": "RLZ-B00001", "path": "pkg/new.py"}],
            "retired": [{"id": "PRF-C00001", "path": "tests/t.py"}],
            "reanchored": [{"id": "RLZ-D00001", "after": {"path": "pkg/moved.py"}}],
        },
    }
    expected = required_covers(stale_item) | required_covers(touched_item)
    assert expected == {"RLZ-A00001", "RLZ-B00001", "PRF-C00001", "RLZ-D00001"}

    bundle = {
        "state": "complete",
        "linkedItems": [
            {
                "invariantId": "INV-AAAAAA",
                "worklistItemKind": "stale_invariant",
                "anchors": [
                    {"entryId": "RLZ-A00001", "path": "pkg/old.py", "entryClass": "stale_at_base"}
                ],
                "hunks": [],
            },
            {
                "invariantId": "INV-AAAAAA",
                "worklistItemKind": "touched_invariant",
                "anchors": [
                    {"entryId": "RLZ-A00001", "path": "pkg/old.py", "entryClass": "untouched"},
                    {
                        "entryId": "RLZ-B00001",
                        "path": "pkg/new.py",
                        "entryClass": "added",
                        "knowledgeChange": "added",
                    },
                ],
                "knowledgeChanges": {
                    "added": [{"id": "RLZ-B00001", "path": "pkg/new.py"}],
                    "retired": [{"id": "PRF-C00001", "path": "tests/t.py"}],
                    "reanchored": [{"id": "RLZ-D00001", "after": {"path": "pkg/moved.py"}}],
                },
                "hunks": [{"path": "pkg/new.py", "diffText": "@@ -0,0 +1 @@\n+x = 1\n"}],
            },
        ],
        "obligations": {"worklistItems": [stale_item, touched_item]},
    }
    cfg = _make_cfg(tmp_path / "dup")
    s0 = _make_stage0(bundle=bundle, file_diffs={"pkg/new.py": "+x = 1\n"})
    res = Stage2Result()
    raw_invs, owned = stage2_knowledge._collect_invariant_rows(
        Stage2Inputs(cfg, s0, bundle, cast(Any, object()), HandoffDraft(), ProvenanceLedger()), res
    )
    assert set(raw_invs["INV-AAAAAA"]["required_cover_ids"]) == expected
    assert expected <= owned["INV-AAAAAA"]
    assert {"pkg/old.py", "pkg/new.py", "tests/t.py", "pkg/moved.py"} <= set(
        res.linked_paths_by_inv["INV-AAAAAA"]
    )
    r3_owned, r3_req = stage3_rctx.extract_bundle_cover_maps(bundle)
    assert set(r3_req["INV-AAAAAA"]) == expected and expected <= set(r3_owned["INV-AAAAAA"])


def _due_deferral_reply(mode: str, followup_id: str) -> dict[str, Any]:
    if mode == "redefer":
        fields: dict[str, Any] = {
            "redefer": {
                "targetId": "DFR-AA1111",
                "reason": "Moved to followup leaf.",
                "condition": {"task": followup_id},
            }
        }
        disp, reason = "re_deferred", "Re-deferred due DFR-AA1111 to L121."
    else:
        fields = {"lift": {"targetId": "DFR-AA1111", "reason": "No doc edit required."}}
        disp, reason = "deferral_lifted", "Lifted due DFR-AA1111 cleanly."
    return {
        "items": [
            {
                "id": "DPD-AA1111",
                "action": "redefer",
                "record": {
                    "id": "DPD-AA1111",
                    "key": "DPD-AA1111",
                    "kind": "dependent",
                    "fields": fields,
                },
                "history_row": {"subject": "DPD-AA1111", "disposition": disp, "reason": reason},
            }
        ]
    }


def _due_deferral_dependent_docs(
    code_base: str, stands: list[dict[str, Any]], leaf_id: str, done_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    base_dep = {
        "schema": "ar-dependent/v1",
        "revision": 1,
        "confirmed": {
            "task": "260101-OLD-L1",
            "role": "curator",
            "commit": code_base,
            "statement": "Base.",
        },
        "origin": ORIGIN,
    }
    dep_due = {
        **base_dep,
        "id": "DPD-AA1111",
        "document": "docs/guide.md",
        "stands_on": stands,
        "deferrals": [
            {
                "id": "DFR-AA1111",
                "passage": "Section 1",
                "reason": "Due in L120.",
                "condition": {"task": leaf_id},
                "owner": "worker",
                "createdAt": "2026-12-30T00:00:00Z",
                "createdByLeaf": "261112-BUG-L119",
            }
        ],
    }
    dep_warn = {
        **base_dep,
        "id": "DPD-BB2222",
        "document": "docs/warn.md",
        "stands_on": stands[:1],
        "deferrals": [
            {
                "id": "DFR-BB2222",
                "passage": "Section 2",
                "reason": "Orphaned warning only.",
                "condition": {"task": done_id},
                "owner": "worker",
                "createdAt": "2026-12-30T00:00:00Z",
                "createdByLeaf": "261112-BUG-L119",
            }
        ],
    }
    return dep_due, dep_warn


def _due_deferral_extra_tasks(followup_id: str, done_id: str) -> list[dict[str, Any]]:
    return [
        {
            "id": followup_id,
            "slug": "121_followup",
            "title": "Followup",
            "kind": "subTask",
            "repo": "agents-remember",
            "type": "Code",
            "status": "planning",
            "createdAt": "2027-01-01T00:00",
        },
        {
            "id": done_id,
            "slug": "100_done",
            "title": "Done",
            "kind": "subTask",
            "repo": "agents-remember",
            "type": "Code",
            "status": "Completed",
            "createdAt": "2027-01-01T00:00",
        },
    ]


def _make_due_deferral_enclosure(
    tmp_path: Path, *, delete_extra_link: bool = False
) -> tuple[Path, Any, str, str]:
    leaf_id, followup_id, done_id = "261112-BUG-L120", "261112-BUG-L121", "261112-BUG-L100"
    code, mem = tmp_path / "code", tmp_path / "mem"
    init_repository(code)
    code_files = {
        "src/fresh.py": "VAL = 1\n",
        "src/unrelated.py": "OTHER = 1\n",
        "docs/guide.md": "# Guide\n",
        "docs/warn.md": "# Warn\n",
    }
    if delete_extra_link:
        code_files["src/gone.py"] = "GONE = 1\n"
    write_text_files(code, code_files)
    code_base = commit_all(code, "base code")
    stands = [
        {
            "kind": "file",
            "path": "src/fresh.py",
            "blob": git_blob_oid(code, code_base, "src/fresh.py"),
        }
    ]
    if delete_extra_link:
        stands.append(
            {
                "kind": "file",
                "path": "src/gone.py",
                "blob": git_blob_oid(code, code_base, "src/gone.py"),
            }
        )
    dep_due, dep_warn = _due_deferral_dependent_docs(code_base, stands, leaf_id, done_id)
    init_repository(mem)
    write_text_files(
        mem,
        {
            ".gitignore": ".agents-remember/\n",
            LAYOUT_MARKER_PATH: INTEGRITY_LAYOUT,
            "onboarding/overview.md": "# Overview\n",
            "knowledge/dependents/DPD-AA1111-guide.json": canonical_text(dep_due),
            "knowledge/dependents/DPD-BB2222-warn.json": canonical_text(dep_warn),
        },
    )
    mem_base = commit_all(mem, f"base mem\n\nCode-Commit: {code_base}")
    coord, cfg = write_leaf_enclosure(
        tmp_path,
        (code, mem),
        (code_base, mem_base),
        leaf_id=leaf_id,
        extra_tasks=_due_deferral_extra_tasks(followup_id, done_id),
    )
    write_text_files(cfg.code_root, {"src/unrelated.py": "OTHER = 2\n"})
    if delete_extra_link:
        (cfg.code_root / "src/gone.py").unlink()
    code_cand = commit_all(cfg.code_root, "leaf edit")
    return coord, cfg, code_base, code_cand


def _run_due_deferral_e2e_case(
    tmp_path: Path, *, mode: str, delete_extra_link: bool = False
) -> None:
    leaf_id, followup_id = "261112-BUG-L120", "261112-BUG-L121"
    coord, cfg, code_base, code_cand = _make_due_deferral_enclosure(
        tmp_path, delete_extra_link=delete_extra_link
    )
    built, _ = build_for_request(BundleRequest(contract_path=cfg.contract_path))
    bundle = dict(built.document)
    obs = bundle["obligations"]
    assert bundle["state"] == "complete"
    assert [b["recordId"] for b in obs["deferrals"]["blocking"]] == ["DPD-AA1111"]
    assert [w["recordId"] for w in obs["deferrals"]["warnings"]] == ["DPD-BB2222"]
    if not delete_extra_link:
        assert obs["touchedStaleDependents"] == []

    s0 = replace(_make_stage0(bundle=bundle), leaf_id=leaf_id, base_commit=code_base)
    s2_in = Stage2Inputs(cfg, s0, bundle, cast(Any, object()), HandoffDraft(), ProvenanceLedger())
    items = stage2_relations._collect_dependent_items(s2_in, obs["worklistItems"])
    assert [it["id"] for it in items] == ["DPD-AA1111"]
    due_item = items[0]
    assert due_item["has_blocking_deferral"] is True
    assert due_item["blocking_deferral_ids"] == ["DFR-AA1111"]

    cl = BatchModelClient(
        backend=_ScriptedBackend(replies=[_due_deferral_reply(mode, followup_id)]),
        system_prompt="sys",
    )
    draft, prov, s2_res = HandoffDraft(), ProvenanceLedger(), Stage2Result()
    run_stage2b(
        Stage2Inputs(cfg, s0, bundle, cl, draft, prov),
        s2_res,
        StagePromptContext(leaf_id=leaf_id, task_doc_ref="leaf.json"),
        stage2_knowledge.exec_stage2_batch,
    )
    assert len(draft.records) == 1
    for forbidden in ("document", "confirmed", "stands_on_patch"):
        assert forbidden not in draft.records[0]["fields"]

    report = write_knowledge(
        WriteRequest(
            memory_root=cfg.memory_root,
            code_root=cfg.code_root,
            owner=Owner(kind="leaf", id=leaf_id, task="261112-BUG"),
            handoff_path="handoff.json",
            document=draft.to_strict_dict(),
            commit=True,
            coordination_root=coord,
            repo_name="agents-remember",
            worklist={"schema": "ar-worklist/v1", "items": []},
        )
    )
    assert report.state == "written", report.to_document()
    cand_mem = commit_all(cfg.memory_root, f"after {mode}")
    refusing, warnings = deferral_gate_findings(
        GateTrees(
            code_repository=cfg.code_root,
            code_tree=code_cand,
            memory_repository=cfg.memory_root,
            memory_tree=cand_mem,
            validation_bases=(code_base,),
            base_code_commit=code_base,
            coordination_root=coord,
            repo_name="agents-remember",
        ),
        leaf_id,
    )
    assert refusing == [] and [w.code for w in warnings] == ["knowledge-deferral-orphaned"]


def test_due_task_blocking_deferrals_redefer_and_lift_end_to_end(tmp_path: Path) -> None:
    """Due blocking DFR-* resolves cleanly via redefer/lift even with unresolvable stands_on."""
    _run_due_deferral_e2e_case(tmp_path / "redefer", mode="redefer")
    _run_due_deferral_e2e_case(tmp_path / "lift", mode="lift")
    _run_due_deferral_e2e_case(tmp_path / "unresolvable", mode="redefer", delete_extra_link=True)


def _assert_redefer_confirmation_and_prompt_guards(due_item: dict[str, Any]) -> None:
    for bad_key, bad_val in (
        ("confirmed", {"statement": "Confirmed."}),
        ("document", "docs/guide.md"),
        ("stands_on", []),
        ("stands_on_patch", {"keep_unchanged": True}),
        ("resolveDeferrals", ["DFR-AA1111"]),
    ):
        mixed_err = stage2_relations._validate_dependent_reply(
            due_item,
            {
                "action": "redefer",
                "record": {
                    "id": "DPD-AA1111",
                    "key": "DPD-AA1111",
                    "kind": "dependent",
                    "fields": {
                        "lift": {"targetId": "DFR-AA1111", "reason": "Lift."},
                        bad_key: bad_val,
                    },
                },
                "history_row": {
                    "subject": "DPD-AA1111",
                    "disposition": "deferral_lifted",
                    "reason": "ok",
                },
            },
        )
        assert mixed_err is not None and "redefer_forbids_confirmation_fields" in mixed_err

    missing_row_err = stage2_relations._validate_dependent_reply(
        due_item,
        {
            "action": "redefer",
            "record": {
                "id": "DPD-AA1111",
                "key": "DPD-AA1111",
                "kind": "dependent",
                "fields": {"lift": {"targetId": "DFR-AA1111", "reason": "Lift."}},
            },
            "history_row": None,
        },
    )
    assert missing_row_err is not None and "deferral_lifted" in missing_row_err

    prompt = build_stage2b_prompt(
        "dependents", [due_item], StagePromptContext(leaf_id="L120", task_doc_ref="leaf.json")
    )
    for token in ("has_blocking_deferral=false", "blocking_deferral_ids", "deferral_lifted"):
        assert token in prompt


def test_blocking_deferral_target_id_confirmation_and_prompt_guards() -> None:
    """Stage 2B rejects wrong deferral targetId, mixed confirmation keys, skip/confirm, and documents rules."""
    due_item = {
        "id": "DPD-AA1111",
        "document_state": "live",
        "document_edited": False,
        "deferred": True,
        "has_blocking_deferral": True,
        "blocking_deferral_ids": ["DFR-AA1111"],
        "deferral_ids": ["DFR-AA1111", "DFR-BB2222"],
    }
    skip_err = stage2_relations._validate_dependent_reply(
        due_item, {"action": "skip_deferred_unedited", "record": None, "history_row": None}
    )
    assert skip_err is not None and "blocking_deferral_forbids_skip" in skip_err

    conf_err = stage2_relations._validate_dependent_reply(
        due_item,
        {
            "action": "confirm",
            "record": None,
            "history_row": {"subject": "DPD-AA1111", "disposition": "no_impact", "reason": "ok"},
        },
    )
    assert conf_err is not None and "blocking_deferral_requires_redefer_or_lift" in conf_err

    wrong_target_err = stage2_relations._validate_dependent_reply(
        due_item,
        {
            "action": "redefer",
            "record": {
                "id": "DPD-AA1111",
                "key": "DPD-AA1111",
                "kind": "dependent",
                "fields": {"lift": {"targetId": "DFR-BB2222", "reason": "Warning only."}},
            },
            "history_row": {
                "subject": "DPD-AA1111",
                "disposition": "deferral_lifted",
                "reason": "ok",
            },
        },
    )
    assert wrong_target_err is not None and "blocking_deferral_target_mismatch" in wrong_target_err
    assert "DFR-AA1111" in wrong_target_err
    _assert_redefer_confirmation_and_prompt_guards(due_item)
