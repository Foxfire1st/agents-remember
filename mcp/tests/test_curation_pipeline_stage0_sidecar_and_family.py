"""Unit and E2E tests for Stage 0 path/symlink safety, onboarding prefix keying, sidecars, and families."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from agents_remember.application.citation_fix_converted import converted_citation_fix
from agents_remember.application.curation_pipeline import ar_bridge, bundle_gate
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.config import HarnessAbort, StopReason
from agents_remember.application.curation_pipeline.draft import HandoffDraft, ProvenanceLedger
from agents_remember.application.curation_pipeline.prompts import (
    StagePromptContext,
    build_stage2b_prompt,
)
from agents_remember.application.curation_pipeline.stage0 import prep as stage0_prep
from agents_remember.application.curation_pipeline.stage1 import cards as stage1_cards
from agents_remember.application.curation_pipeline.stage1 import renderer as stage1_renderer
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Inputs, Stage1Result
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.candidate_briefs import (
    load_same_file_live_invariants,
)
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    Stage2Inputs,
    Stage2Result,
)
from agents_remember.application.curation_pipeline.stage3 import publish as stage3_publish
from agents_remember.application.curation_pipeline.stage3 import rejudge as stage3_rejudge
from agents_remember.application.curation_pipeline.stage3 import rejudge_context as stage3_rctx
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleRequest,
    build_for_request,
)
from agents_remember.application.knowledge_gate import evaluate_leaf_gate
from agents_remember.application.knowledge_worklist.leaf import CandidateTrees
from agents_remember.application.knowledge_writer import Owner, WriteRequest, write_knowledge
from agents_remember.application.knowledge_writer import family_rows as kw_family_rows
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
from agents_remember.worktrees.modules.git import worktree_candidate_tree
from agents_remember.worktrees.worktree_contract import load_contract
from curation_pipeline_test_support import (
    INTEGRITY_LAYOUT,
    _make_cfg,
    _make_stage0,
    _ScriptedBackend,
    _StubBridge,
    write_text_files,
)
from knowledge_writer_test_support import (
    BASE_FAMILY,
    BASE_INVARIANT,
    LEAF_ID,
    TASK_ID,
    build_world,
    commit_all,
    git,
    read_json,
)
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
from writer_worklist_test_support import prepare_worklist


def _make_world(tmp_path: Path) -> World:
    world = World(root=tmp_path, code=tmp_path / "code", memory=tmp_path / "memory")
    init_repository(world.code)
    world.code_base = world.code_commit(
        {REVIEW: REVIEW_V1, OTHER: OTHER_V1, TESTS: TESTS_V1, LINES: LINES_V1, DATA: DATA_V1}
    )
    init_repository(world.memory)
    world.memory_base = world.memory_commit(base_memory(world, world.code_base), world.code_base)
    return world


def test_stage0_symlink_confinement_git_z_glob_and_recreated_overlap(tmp_path: Path) -> None:
    """Stage 0 uses -z + --literal-pathspecs, confines symlinks, and captures staged-rm recreates."""
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("TOP_SECRET_HOST_CONTENT\n", encoding="utf-8")
    outside_test = outside / "test_outside.py"
    outside_test.write_text("def test_leaked_secret():\n    pass\n", encoding="utf-8")

    code = tmp_path / "repo"
    init_repository(code)
    quoted_tracked = 'src/café "quoted" file.py'
    write_text_files(
        code,
        {
            quoted_tracked: "A = 1\n",
            "src/a*.py": "GLOB = 1\n",
            "src/abc.py": "SIBLING = 1\n",
            "src/recreate.py": "OLD = 1\n",
            "src/recreate_link.py": "ORIG = 1\n",
            "tests/test_real.py": "def test_legit():\n    assert True\n",
        },
    )
    base = commit_all(code, "base")

    (code / quoted_tracked).write_text("A = 2\n", encoding="utf-8")
    (code / "src/a*.py").write_text("GLOB = 2\n", encoding="utf-8")
    (code / "src/abc.py").write_text("SIBLING = 2\n", encoding="utf-8")
    git(code, "rm", "-q", "src/recreate.py", "src/recreate_link.py")
    (code / "src/recreate.py").write_text("NEW_LIVE = 9\n", encoding="utf-8")
    os.symlink(secret, code / "src/recreate_link.py")

    untracked_utf8 = "src/new café file.py"
    (code / untracked_utf8).write_text("B = 3\n", encoding="utf-8")
    os.symlink(secret, code / "src/leak_link.py")
    os.symlink(outside, code / "src/dir_link")
    os.symlink(outside_test, code / "tests/test_evil_link.py")

    changed, diffs = stage0_prep.capture_file_diffs(code, base)
    assert {quoted_tracked, untracked_utf8, "src/a*.py", "src/abc.py", "src/recreate.py"} <= set(
        changed
    )
    assert all(not p.startswith('"') for p in changed)
    assert "+A = 2" in diffs[quoted_tracked] and "+B = 3" in diffs[untracked_utf8]
    assert "+GLOB = 2" in diffs["src/a*.py"] and "SIBLING" not in diffs["src/a*.py"]
    assert "-OLD = 1" in diffs["src/recreate.py"] and "+NEW_LIVE = 9" in diffs["src/recreate.py"]
    assert "untracked symlink" in diffs["src/leak_link.py"]
    assert "untracked symlink" in diffs["src/recreate_link.py"]
    assert "TOP_SECRET_HOST_CONTENT" not in "\n".join(diffs.values())

    scanned = stage0_prep.scan_test_files(code, ["tests/test_evil_link.py", "tests/test_real.py"])
    assert "tests/test_evil_link.py" not in scanned
    assert [t.nodeid for t in scanned["tests/test_real.py"]] == ["tests/test_real.py::test_legit"]


def _assert_nested_citation_fix_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested_card: str, nested_sidecar: str
) -> None:
    seen_docs: list[tuple[str, ...] | None] = []

    def _fake_cf(_rt: Any, **kwargs: Any) -> dict[str, Any]:
        seen_docs.append(kwargs["operation_scope"].documents)
        return {"ok": True, "authoring": {"refused": []}}

    cfg = _make_cfg(tmp_path / "br")
    monkeypatch.setattr(ar_bridge, "load_config", lambda _p: object())
    monkeypatch.setattr(ar_bridge, "load_contract", lambda _p: object())
    monkeypatch.setattr(ar_bridge._mt, "citation_fix_tool", _fake_cf)
    s1_in = Stage1Inputs(
        cfg,
        _make_stage0(),
        InProcessARBridge(cfg),
        BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys"),
        HandoffDraft(),
        ProvenanceLedger(),
    )
    stage1_cards._verify_pass2_citations(s1_in, [nested_card])
    assert seen_docs == [("onboarding/x.py.md",)]
    first_docs = seen_docs[0]
    assert first_docs is not None

    real_code, real_mem = tmp_path / "nested_code", tmp_path / "nested_mem"
    init_repository(real_code)
    write_text_files(real_code, {"onboarding/x.py": "def nested_helper():\n    return 1\n"})
    commit_all(real_code, "add nested onboarding source")
    write_text_files(
        real_mem,
        {
            LAYOUT_MARKER_PATH: INTEGRITY_LAYOUT,
            nested_card: (
                "# `onboarding/x.py`\n\n## Evidence\n\n"
                "| Finding | Anchor | Source |\n| --- | --- | --- |\n"
                "| Helper returns one. | `nested_helper` | onboarding/x.py |\n"
            ),
        },
    )
    cf_res = converted_citation_fix(real_mem, real_code, documents=[first_docs[0]], dry_run=False)
    assert cf_res["ok"] is True and cf_res["authoring"]["refused"] == []
    assert (real_mem / nested_sidecar).is_file()
    assert not (real_mem / "onboarding" / "x.py.json").exists()


def _assert_nested_reloc_and_stage1_targets(
    tmp_path: Path, nested_card: str, nested_sidecar: str
) -> None:
    nested_ov_card = "onboarding/onboarding/overview.md"
    nested_ov_sidecar = "onboarding/onboarding/overview.json"
    mem = tmp_path / "mem"
    write_text_files(
        mem,
        {
            nested_ov_card: "# Nested\n\n## A\n\n- Fact [1]\n\nTrailing prose.\n",
            "onboarding/overview.md": "# Root\n\n## A\n\n- Root [1]\n\nTrailing prose.\n",
        },
    )
    reloc = stage0_prep._relocate_bundle_overviews(
        mem,
        {
            "obligations": {
                "referenceAnchors": {
                    "bySidecar": [
                        {"sidecar": nested_ov_sidecar, "document": "onboarding/overview.md"}
                    ]
                },
                "worklistItems": [],
            }
        },
    )
    assert reloc == [nested_ov_card]

    _, refs = stage1_cards.collect_stage1_targets(
        {
            "obligations": {
                "worklistItems": [],
                "referenceAnchors": {
                    "bySidecar": [
                        {
                            "sidecar": nested_sidecar,
                            "document": "onboarding/x.py.md",
                            "judgmentCount": 1,
                            "judgmentAnchors": [{"field": "references.1.targets.0"}],
                        }
                    ]
                },
            }
        }
    )
    assert list(refs) == [nested_card]

    # Newly planned nested cards (not on disk) keep exact identity in _pass2_bad_cards.
    assert stage1_cards._pass2_bad_cards(
        {
            "stale": [{"document": "onboarding/x.py.md"}],
            "refused": [{"card": nested_card}],
            "unreadableSidecars": ["onboarding/x.py.md"],
        },
        [nested_card],
    ) == [nested_card]


def test_onboarding_nested_prefix_keying_symlink_lstat_and_unplanned_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nested onboarding/onboarding/x.py.md stays exact across Stage 0/1/bridge without symlink follow."""
    nested_card = "onboarding/onboarding/x.py.md"
    nested_sidecar = "onboarding/onboarding/x.py.json"
    assert (
        bundle_gate.sidecar_entry_card_rel(
            {"sidecar": nested_sidecar, "document": "onboarding/x.py.md"}
        )
        == nested_card
    )
    assert (
        stage1_renderer.as_onboarding_rel("onboarding/x.py.md", onboarding_relative=True)
        == nested_card
    )
    assert stage1_renderer.card_to_source_path(nested_card) == "onboarding/x.py"
    assert stage1_renderer.source_to_card_paths("onboarding/x.py") == (nested_card, nested_sidecar)

    # Symlink at onboarding/onboarding/x.py.md must NOT be followed by sidecar_entry_card_rel.
    sym_mem, ext = tmp_path / "sym_mem", tmp_path / "ext.md"
    ext.write_text("# external\n", encoding="utf-8")
    (sym_mem / "onboarding" / "onboarding").mkdir(parents=True)
    os.symlink(ext, sym_mem / nested_card)
    assert (
        bundle_gate.sidecar_entry_card_rel({"document": "onboarding/x.py.md"}, memory_root=sym_mem)
        == "onboarding/x.py.md"
    )
    _assert_nested_reloc_and_stage1_targets(tmp_path, nested_card, nested_sidecar)
    _assert_nested_citation_fix_roundtrip(tmp_path, monkeypatch, nested_card, nested_sidecar)


def _stage3_ctx_for_sidecar(tmp_path: Path, mem: Path, paths: list[str]) -> Any:
    cfg = replace(_make_cfg(tmp_path / "s3_cfg"), memory_root=mem)
    return stage3_rejudge.Stage3Inputs(
        cfg=cfg,
        stage0=_make_stage0(file_diffs={p: "+x = 1\n" for p in paths}),
        stage1=Stage1Result(),
        stage2=Stage2Result(),
        bridge=cast(Any, _StubBridge(mem, cfg.code_root)),
        client=BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys"),
        draft=HandoffDraft(),
        provenance=ProvenanceLedger(),
    )


def test_sidecar_confinement_whitespace_and_stage3_malformed_json_abort(tmp_path: Path) -> None:
    """Stage 2 and Stage 3 sidecar readers reject traversal, whitespace, symlinks, and bad JSON."""
    no_onb = tmp_path / "no_onb"
    no_onb.mkdir()
    with pytest.raises(HarnessAbort):
        bundle_gate.load_confined_onboarding_sidecar_json(no_onb, "../outside/evil")

    mem, outside = tmp_path / "mem", tmp_path / "outside"
    outside.mkdir()
    write_text_files(
        mem,
        {
            "knowledge/invariants/INV-AAAAAA-rule.json": canonical_text(
                {
                    "schema": "ar-invariant/v1",
                    "id": "INV-AAAAAA",
                    "revision": 1,
                    "title": "Rule",
                    "statement": "Hold.",
                    "applicability": "All.",
                    "conditions": [],
                    "exclusions": [],
                    "supersedes": [],
                    "admission": "legacy-unassessed",
                    "origin": ORIGIN,
                }
            ),
            "onboarding/src/valid.py.json": json.dumps(
                {"realizes": [{"invariant": "INV-AAAAAA", "id": "RLZ-A00001", "role": "enforces"}]}
            ),
            "onboarding/src/broken.py.json": "{not json",
            "onboarding/src/list.py.json": '["not-an-object"]',
        },
    )
    (mem / "onboarding/src/badutf8.py.json").write_bytes(b"\xff\xfe\x00")
    evil_sc = outside / "evil.json"
    evil_sc.write_text(
        json.dumps({"realizes": [{"invariant": "INV-AAAAAA", "id": "RLZ-EVIL01"}]}),
        encoding="utf-8",
    )
    os.symlink(evil_sc, mem / "onboarding/src/escaped.py.json")

    per_file, by_id = load_same_file_live_invariants(mem, ["src/valid.py", "src/absent.py"])
    assert list(per_file) == ["src/valid.py"] and "INV-AAAAAA" in by_id

    bad_paths = (
        " src/valid.py",
        "src/valid.py ",
        "../outside/evil",
        "src/escaped.py",
        "src/broken.py",
        "src/list.py",
        "src/badutf8.py",
    )
    for bad_p in bad_paths:
        for fn in (
            lambda p=bad_p: load_same_file_live_invariants(mem, [p]),
            lambda p=bad_p: stage3_rctx.sidecar_owned_entry_ids(mem, "INV-AAAAAA", [p]),
            lambda p=bad_p: stage3_rejudge._add_draft_and_sidecar_paths(
                set(), _stage3_ctx_for_sidecar(tmp_path, mem, [p]), {"INV-AAAAAA"}
            ),
        ):
            with pytest.raises(HarnessAbort) as exc:
                fn()
            assert exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT

    # Symlinked onboarding/ root aborts in Stage 2 AND Stage 3.
    sym_root_mem = tmp_path / "sym_root_mem"
    sym_root_mem.mkdir()
    os.symlink(outside, sym_root_mem / "onboarding")
    for fn in (
        lambda: load_same_file_live_invariants(sym_root_mem, ["src/valid.py"]),
        lambda: stage3_rctx.sidecar_owned_entry_ids(sym_root_mem, "INV-AAAAAA", ["src/valid.py"]),
        lambda: stage3_rejudge._add_draft_and_sidecar_paths(
            set(), _stage3_ctx_for_sidecar(tmp_path, sym_root_mem, ["src/valid.py"]), {"INV-AAAAAA"}
        ),
    ):
        with pytest.raises(HarnessAbort) as root_exc:
            fn()
        assert root_exc.value.stop_reason is StopReason.SCHEMA_OR_REGISTRY_DRIFT


def _assert_stage2_stage3_family_replacement(
    tmp_path: Path, world: World, bundle: dict[str, Any], fam_entry: dict[str, Any]
) -> None:
    cfg = replace(_make_cfg(tmp_path / "s2"), memory_root=world.memory)
    s0 = _make_stage0(bundle=bundle)
    s2_in = Stage2Inputs(cfg, s0, bundle, cast(Any, object()), HandoffDraft(), ProvenanceLedger())
    fam_items = stage2_relations._collect_family_items(
        s2_in, Stage2Result(), bundle["obligations"]["worklistItems"]
    )
    fam_item = next(it for it in fam_items if it["id"] == "FAM-F00001")
    assert fam_item["base_members"] == ["INV-AAAAAA"]
    assert set(fam_item["required_members"]) == {"INV-AAAAAA", "INV-BBBBBB"}

    repl_rec = {
        "id": "FAM-F00001",
        "key": "FAM-F00001",
        "kind": "family",
        "fields": {"members": ["INV-AAAAAA"]},
        "keep": ["title", "guarantee", "routes", "admission"],
    }
    assert (
        stage2_relations._validate_family_reply(
            fam_item,
            {
                "disposition": "changed",
                "records": [repl_rec],
                "history_row": {
                    "subject": "FAM-F00001",
                    "disposition": "changed",
                    "effect": "narrow",
                    "examined": ["INV-AAAAAA"],
                    "reason": "Removed transient INV-BBBBBB.",
                },
            },
        )
        is None
    )
    extra_err = stage2_relations._validate_family_reply(
        fam_item,
        {
            "disposition": "changed",
            "records": [repl_rec],
            "history_row": {
                "subject": "FAM-F00001",
                "disposition": "changed",
                "effect": "narrow",
                "examined": ["INV-AAAAAA", "INV-BBBBBB"],
                "reason": "Kept stale transient INV-BBBBBB in examined.",
            },
        },
    )
    assert extra_err is not None and "extra_family_examined" in extra_err
    assert "base_members" in build_stage2b_prompt(
        "families", [fam_item], StagePromptContext(leaf_id="L120", task_doc_ref="leaf.json")
    )

    draft_repl = HandoffDraft(records=[repl_rec])
    ctx = stage3_rejudge.Stage3Inputs(
        cfg=cfg,
        stage0=s0,
        stage1=Stage1Result(post_stage1_bundle=bundle),
        stage2=Stage2Result(),
        bridge=cast(Any, _StubBridge(cfg.memory_root, cfg.code_root, bundle=bundle)),
        client=BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys"),
        draft=draft_repl,
        provenance=ProvenanceLedger(),
    )
    info = stage3_publish._build_stored_family_info(
        ctx, "FAM-F00001", fam_entry, ["INV-AAAAAA", "INV-BBBBBB"], ["INV-AAAAAA"]
    )
    assert info is not None and info["required_members"] == ["INV-AAAAAA"]


def _assert_empty_family_transient_cycle_writer_and_gate(tmp_path: Path) -> None:
    """Empty->B->Empty changed-guarantee cycle writes cleanly and passes recomputed leaf gate."""
    world = build_world(tmp_path / "empty_cycle")
    fam_path = f"knowledge/families/{BASE_FAMILY}-landing.json"
    fam = read_json(world.memory, fam_path)
    fam["members"] = []
    write_text_files(world.memory, {fam_path: canonical_text(fam)})
    base_tip = commit_all(world.memory, "empty family base")
    lines = world.contract.read_text(encoding="utf-8").splitlines()
    in_mem = False
    for i, ln in enumerate(lines):
        if ln == "memory:":
            in_mem = True
        elif in_mem and ln.startswith("  base_commit:"):
            lines[i] = f"  base_commit: {base_tip}"
            break
    world.contract.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Dirty scratch transiently adds BASE_INVARIANT and updates guarantee.
    fam_dirty = {**fam, "revision": 2, "members": [BASE_INVARIANT], "guarantee": "Transient draft."}
    write_text_files(world.memory, {fam_path: canonical_text(fam_dirty)})
    prepared = prepare_worklist(
        WriteRequest(
            world.memory,
            world.code,
            Owner(task=TASK_ID, kind="leaf", id=LEAF_ID),
            "notes/handoff.json",
            {
                "records": [
                    {
                        "key": BASE_FAMILY,
                        "kind": "family",
                        "id": BASE_FAMILY,
                        "fields": {"members": [], "guarantee": "Clarified empty guarantee."},
                        "keep": ["title", "routes", "admission"],
                    }
                ],
                "history": [
                    {
                        "subject": BASE_FAMILY,
                        "disposition": "changed",
                        "effect": "clarify",
                        "examined": [],
                        "reason": "Removed transient member and clarified empty family guarantee.",
                    }
                ],
            },
            commit=True,
        ),
        contract=world.contract,
    )
    written = write_knowledge(prepared)
    assert written.state == "written", written.render()
    contract = load_contract(world.contract)
    cand = CandidateTrees(
        code=worktree_candidate_tree(world.code, tmp_path / "idx_code"),
        memory=worktree_candidate_tree(world.memory, tmp_path / "idx_mem"),
    )
    gate = evaluate_leaf_gate(contract, cand, parent_memory_tip=base_tip, persist_worklist=False)
    assert gate is not None
    open_fam = [
        f for f in gate.findings if f.code == "knowledge-item-open" and BASE_FAMILY in f.message
    ]
    assert open_fam == [], open_fam


def test_family_base_members_exactness_replacement_and_empty_cycle_end_to_end(
    tmp_path: Path,
) -> None:
    """baseMembers emits iff set(base)!=set(cand); replacement requires exact base U proposed."""
    world = _make_world(tmp_path / "w")
    fam_file = next((world.memory / "knowledge/families").glob("FAM-F00001*.json"))
    fam_path = fam_file.relative_to(world.memory).as_posix()
    fam_doc = json.loads(fam_file.read_text(encoding="utf-8"))
    fam_doc["members"] = ["INV-AAAAAA"]
    world.memory_base = world.memory_commit({fam_path: canonical_text(fam_doc)}, world.code_base)

    cand_code = world.code_commit(
        {REVIEW: REVIEW_V1.replace("return path not in LISTED", "return path not in set(LISTED)")}
    )
    world.memory_commit(
        {
            fam_path: canonical_text(
                {**fam_doc, "revision": 2, "members": ["INV-AAAAAA", "INV-BBBBBB"]}
            )
        },
        cand_code,
    )
    built, _ = build_for_request(
        BundleRequest(
            code_repository=world.code,
            base=world.code_base,
            candidate=cand_code,
            memory_repository=world.memory,
            memory_base=world.memory_base,
            memory_candidate="HEAD",
            owner="261112-BUG-L120",
        )
    )
    bundle = dict(built.document)
    fam_entry = bundle["familyCatalog"]["FAM-F00001"]
    assert fam_entry["members"] == ["INV-AAAAAA", "INV-BBBBBB"]
    assert fam_entry["baseMembers"] == ["INV-AAAAAA"]

    # Unchanged family omits baseMembers.
    world_un = _make_world(tmp_path / "w_un")
    cand_un = world_un.code_commit(
        {REVIEW: REVIEW_V1.replace("return path not in LISTED", "return path not in set(LISTED)")}
    )
    built_un, _ = build_for_request(
        BundleRequest(
            code_repository=world_un.code,
            base=world_un.code_base,
            candidate=cand_un,
            memory_repository=world_un.memory,
            memory_base=world_un.memory_base,
            memory_candidate="HEAD",
            owner="261112-BUG-L120",
        )
    )
    assert "baseMembers" not in built_un.document["familyCatalog"]["FAM-F00001"]

    _assert_stage2_stage3_family_replacement(tmp_path, world, bundle, fam_entry)
    _assert_empty_family_transient_cycle_writer_and_gate(tmp_path)
    _assert_nonempty_family_transient_cycle_writer_and_gate(tmp_path)


def _seed_transient_inv_in_kb(world: Any) -> tuple[str, dict[str, Any], str]:
    fam_path = f"knowledge/families/{BASE_FAMILY}-landing.json"
    fam = read_json(world.memory, fam_path)
    assert fam["members"] == [BASE_INVARIANT]
    inv_src = next((world.memory / "knowledge/invariants").glob(f"{BASE_INVARIANT}*.json"))
    inv_b = {
        **json.loads(inv_src.read_text(encoding="utf-8")),
        "id": "INV-TRAN01",
        "title": "Transient member",
        "statement": "Existing invariant transiently added then removed from FAM.",
    }
    write_text_files(
        world.memory,
        {"knowledge/invariants/INV-TRAN01-transient.json": canonical_text(inv_b)},
    )
    base_tip = commit_all(world.memory, "seed INV-TRAN01 outside FAM in K_B")
    lines = world.contract.read_text(encoding="utf-8").splitlines()
    in_mem = False
    for i, ln in enumerate(lines):
        if ln == "memory:":
            in_mem = True
        elif in_mem and ln.startswith("  base_commit:"):
            lines[i] = f"  base_commit: {base_tip}"
            break
    world.contract.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return fam_path, fam, base_tip


def _assert_family_base_empty_prefix_guard() -> None:
    fake_base = type(
        "_B",
        (),
        {
            "files": {
                "knowledge/families/FAM-F1EXTRA-other.json": json.dumps(
                    {"id": "FAM-F1", "members": []}
                ).encode("utf-8")
            }
        },
    )()
    fake_auth = cast(
        Any,
        type("_A", (), {"memory_base": None, "state": type("_S", (), {"base": fake_base})()})(),
    )
    assert kw_family_rows._base_family_is_empty(fake_auth, "FAM-F1") is False


def _assert_nonempty_family_transient_cycle_writer_and_gate(tmp_path: Path) -> None:
    """A->AB->A transient cycle writes cleanly with examined=[A] and passes recomputed leaf gate."""
    world = build_world(tmp_path / "nonempty_cycle")
    fam_path, fam, base_tip = _seed_transient_inv_in_kb(world)
    fam_dirty = {
        **fam,
        "revision": 2,
        "members": [BASE_INVARIANT, "INV-TRAN01"],
        "guarantee": "Transient draft guarantee.",
    }
    write_text_files(world.memory, {fam_path: canonical_text(fam_dirty)})
    handoff_doc = {
        "records": [
            {
                "key": BASE_FAMILY,
                "kind": "family",
                "id": BASE_FAMILY,
                "fields": {
                    "members": [BASE_INVARIANT],
                    "guarantee": "Clarified A-only guarantee.",
                },
                "keep": ["title", "routes", "admission"],
            }
        ],
        "history": [
            {
                "subject": BASE_FAMILY,
                "disposition": "changed",
                "effect": "clarify",
                "examined": [BASE_INVARIANT],
                "reason": "Removed transient INV-TRAN01 and clarified family guarantee.",
            }
        ],
    }
    req = WriteRequest(
        world.memory,
        world.code,
        Owner(task=TASK_ID, kind="leaf", id=LEAF_ID),
        "notes/handoff.json",
        handoff_doc,
        commit=True,
    )
    written = write_knowledge(prepare_worklist(req, contract=world.contract))
    assert written.state == "written", written.render()
    contract = load_contract(world.contract)
    cand = CandidateTrees(
        code=worktree_candidate_tree(world.code, tmp_path / "idx_code_ab"),
        memory=worktree_candidate_tree(world.memory, tmp_path / "idx_mem_ab"),
    )
    gate = evaluate_leaf_gate(contract, cand, parent_memory_tip=base_tip, persist_worklist=False)
    assert gate is not None
    open_fam = [
        f for f in gate.findings if f.code == "knowledge-item-open" and BASE_FAMILY in f.message
    ]
    assert open_fam == [], open_fam
    _assert_family_base_empty_prefix_guard()
