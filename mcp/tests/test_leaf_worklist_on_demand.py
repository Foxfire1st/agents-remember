"""Focused tests for on-demand leaf worklist resolution, proof refusal text, and CLI --json."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from agents_remember.application import knowledge_write_route
from agents_remember.application.knowledge_worklist import leaf as worklist_leaf
from agents_remember.application.knowledge_worklist.leaf import WORKLIST_FILE_NAME, leaf_worklist
from agents_remember.application.knowledge_worklist.planned_effects import Declaration
from agents_remember.application.knowledge_writer import (
    handoff_test_names,
    leaf_worklist_resolver,
    open_questions,
)
from agents_remember.application.knowledge_writer.code_anchors import CodeSnapshot
from agents_remember.application.knowledge_writer.handoff import (
    read_handoff,
    read_test_reference,
)
from agents_remember.application.knowledge_writer.open_questions import (
    UnavailableOpenQuestions,
)
from agents_remember.application.knowledge_writer.reconsideration import append_questions
from agents_remember.cli.__main__ import main as cli_main
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.mcp.tools.knowledge import WriteToolRequest, knowledge_write_payload
from agents_remember.memory_quality.knowledge_validator import parsed as parsed_mod
from agents_remember.memory_quality.knowledge_validator.trees import knowledge_tree_from_directory
from agents_remember.tasks import TaskDocument, write_task_doc
from agents_remember.worktrees.worktree_contract import load_contract
from knowledge_writer_test_support import (
    BASE_INVARIANT,
    CODE_FILE,
    LEAF_ID,
    SCOPE,
    World,
    build_world,
    contract_text,
    entry,
    target,
    tree_bytes,
)


def _write_mcp(
    world: World, tmp_path: Path, document: dict[str, Any], *, commit: bool
) -> dict[str, Any]:
    return knowledge_write_payload(
        WriteToolRequest(
            contract_path=str(world.contract),
            handoff=document,
            handoff_name="notes/handoff.json",
            authorization_ref="260928-MIK-L99",
            commit=commit,
        ),
        McpRuntimeConfig(
            config_path=tmp_path / "settings.json",
            coordination_root=world.root,
            workspace_root=tmp_path,
            transcript_root=tmp_path / "logs",
        ),
    )


def _simple_handoff() -> dict[str, Any]:
    return {
        "history": [
            {
                "subject": BASE_INVARIANT,
                "disposition": "no_impact",
                "reason": "Checked against code.",
            }
        ]
    }


def test_absent_worklist_recomputes_in_memory_without_persisting_on_commit(
    tmp_path: Path,
) -> None:
    world = build_world(tmp_path)
    wl_path = world.contract.parent / WORKLIST_FILE_NAME
    if wl_path.exists():
        wl_path.unlink()

    # Dry-run: recomputes in memory, leaves worklist file absent and memory unchanged.
    mem_before = tree_bytes(world.memory)
    planned = _write_mcp(world, tmp_path, _simple_handoff(), commit=False)
    assert planned["state"] == "planned", planned
    assert not wl_path.exists()
    assert tree_bytes(world.memory) == mem_before

    # Refused commit=True: atomic — leaves worklist file absent on disk.
    refused = _write_mcp(
        world,
        tmp_path,
        {"entries": [{"id": "E1", "proofs": [{"test": "tests/t.py::Cls.method", "facet": "f"}]}]},
        commit=True,
    )
    assert refused["state"] == "refused", refused
    assert not wl_path.exists()
    assert tree_bytes(world.memory) == mem_before

    # Valid commit=True: writes memory and resolves the worklist in memory without persisting it.
    written = _write_mcp(world, tmp_path, _simple_handoff(), commit=True)
    assert written["state"] == "written", written
    assert not wl_path.exists()


def test_stale_worklist_recomputes_on_demand_and_current_worklist_reuses_without_recompute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = build_world(tmp_path)
    contract = load_contract(world.contract)
    wl_path = world.contract.parent / WORKLIST_FILE_NAME
    initial = leaf_worklist(contract, persist=True)
    assert initial is not None and wl_path.exists()
    stat_before = wl_path.stat()

    # Current worklist on disk: reused without calling leaf_worklist; file untouched.
    calls = 0
    real_leaf_worklist = leaf_worklist_resolver.leaf_worklist

    def _spy(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return real_leaf_worklist(*args, **kwargs)

    monkeypatch.setattr(leaf_worklist_resolver, "leaf_worklist", _spy)
    planned_current = _write_mcp(world, tmp_path, _simple_handoff(), commit=False)
    assert planned_current["state"] == "planned", planned_current
    assert calls == 0
    assert wl_path.stat().st_ino == stat_before.st_ino

    # Edit code worktree so persisted worklist is now stale.
    (world.code / CODE_FILE).write_text(
        (world.code / CODE_FILE).read_text(encoding="utf-8") + "\n# dirty change\n",
        encoding="utf-8",
    )
    stale_bytes = wl_path.read_bytes()

    # Dry-run recomputes in memory without mutating stale file on disk.
    planned_stale = _write_mcp(world, tmp_path, _simple_handoff(), commit=False)
    assert planned_stale["state"] == "planned", planned_stale
    assert calls == 1
    assert wl_path.read_bytes() == stale_bytes

    # Commit=True recomputes in memory and leaves the stale file untouched on disk.
    written_stale = _write_mcp(world, tmp_path, _simple_handoff(), commit=True)
    assert written_stale["state"] == "written", written_stale
    assert calls == 2
    assert wl_path.read_bytes() == stale_bytes


def test_tampered_items_digest_triggers_recompute_on_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = build_world(tmp_path)
    contract = load_contract(world.contract)
    wl_path = world.contract.parent / WORKLIST_FILE_NAME
    doc = leaf_worklist(contract, persist=True)
    assert doc is not None
    # Corrupt items while leaving old digest (stale/tampered)
    doc["items"] = []
    doc["digest"] = "sha256:" + ("0" * 64)
    tampered_bytes = json.dumps(doc).encode("utf-8")
    wl_path.write_bytes(tampered_bytes)

    calls = 0
    real_leaf_worklist = leaf_worklist_resolver.leaf_worklist

    def _spy(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return real_leaf_worklist(*args, **kwargs)

    monkeypatch.setattr(leaf_worklist_resolver, "leaf_worklist", _spy)
    written = _write_mcp(world, tmp_path, _simple_handoff(), commit=True)
    assert written["state"] == "written", written
    assert calls == 1
    assert wl_path.read_bytes() == tampered_bytes


def test_leaf_write_never_persists_worklist_and_skips_index_before_write_on_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = build_world(tmp_path)
    wl_path = world.contract.parent / WORKLIST_FILE_NAME
    if wl_path.exists():
        wl_path.unlink()

    def _forbid_persist(_path: Path, _doc: dict[str, Any]) -> None:
        raise AssertionError("knowledge_write must not call persist_worklist")

    index_calls = 0
    real_index_before = knowledge_write_route.index_before_write

    def _spy_index_before(*args: Any, **kwargs: Any) -> Any:
        nonlocal index_calls
        index_calls += 1
        return real_index_before(*args, **kwargs)

    monkeypatch.setattr(worklist_leaf, "persist_worklist", _forbid_persist)
    monkeypatch.setattr(knowledge_write_route, "index_before_write", _spy_index_before)

    planned = _write_mcp(world, tmp_path, _simple_handoff(), commit=False)
    assert planned["state"] == "planned", planned
    assert index_calls == 0

    written = _write_mcp(world, tmp_path, _simple_handoff(), commit=True)
    assert written["state"] == "written", written
    assert index_calls == 1
    assert not wl_path.exists()


def test_proof_refusal_message_names_double_colon_and_keeps_strict_test_id() -> None:
    bad = "tests/test_landing.py::LandingTests.test_pair_lands_together"
    # TEST_ID must NOT be widened to accept Class.method
    assert handoff_test_names.TEST_ID.fullmatch(bad) is None
    result = read_test_reference(bad)
    assert isinstance(result, str)
    assert "<path>::<Class>::<method>" in result
    assert "Class.method" in result
    assert "{path, symbol}" in result
    assert "{path, locator: {kind: line_range, start, end}}" in result

    # Admitted spellings remain valid
    good = read_test_reference("tests/test_landing.py::LandingTests::test_pair_lands_together")
    assert isinstance(good, handoff_test_names.TestReference)
    assert good.name == "LandingTests.test_pair_lands_together"

    obj = read_test_reference(
        {"path": "tests/test_landing.py", "symbol": "LandingTests.test_pair_lands_together"}
    )
    assert isinstance(obj, handoff_test_names.TestReference)

    _, problems = read_handoff(
        {"entries": [{"id": "E1", "proofs": [{"test": bad, "facet": "proves it"}]}]}
    )
    assert any("<path>::<Class>::<method>" in p.message for p in problems)


def test_knowledge_worklist_cli_accepts_json_flag_with_identical_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = build_world(tmp_path)
    wl_path = world.contract.parent / WORKLIST_FILE_NAME
    if wl_path.exists():
        wl_path.unlink()

    rc1 = cli_main(["knowledge-worklist", "--contract", str(world.contract), "--no-persist"])
    out1 = capsys.readouterr().out
    rc2 = cli_main(
        ["knowledge-worklist", "--contract", str(world.contract), "--no-persist", "--json"]
    )
    out2 = capsys.readouterr().out
    assert rc1 == 0 and rc2 == 0
    assert out1 == out2
    assert not wl_path.exists()
    assert json.loads(out2)["state"] == "complete"

    bundle_dir = tmp_path / "bundle-out"
    rc3 = cli_main(
        [
            "knowledge-worklist",
            "--contract",
            str(world.contract),
            "--bundle-dir",
            str(bundle_dir),
            "--json",
        ]
    )
    out3 = capsys.readouterr().out
    assert rc3 == 0
    assert json.loads(out3)["state"] == "complete"
    assert (bundle_dir / "curation-bundle.json").is_file()


def test_planned_effects_and_requirement_link_currentness_hit_and_miss(tmp_path: Path) -> None:
    expected = (
        Declaration(subject="invariant:INV-1", effect="change", requirement_ref="REQ-1@v1"),
    )
    # Real PlannedReconciliation.summary() emits {"declared": True, "entries": [...]}
    matching = {
        "declared": True,
        "entries": [
            {"subject": "invariant:INV-1", "effect": "change", "requirementRef": "REQ-1@v1"}
        ],
    }
    assert leaf_worklist_resolver._planned_effects_match(matching, expected) is True
    mismatched = {
        "declared": True,
        "entries": [
            {"subject": "invariant:INV-1", "effect": "retire", "requirementRef": "REQ-1@v1"}
        ],
    }
    assert leaf_worklist_resolver._planned_effects_match(mismatched, expected) is False
    assert (
        leaf_worklist_resolver._planned_effects_match(
            {"declared": True, "entries": ["bad"]}, expected
        )
        is False
    )

    # Real reconsideration.links[].target is a string "<repo>/<task_path>#<id>@<version>"
    world = build_world(tmp_path)
    contract = load_contract(world.contract)
    assert contract.coordination_root is not None
    req_dir = (
        contract.coordination_root / "tasks" / "agents-remember" / "260101_demo" / "requirements"
    )
    req_dir.mkdir(parents=True, exist_ok=True)
    manifest = req_dir / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "format": "approved-requirement-corpus",
                "packets": [
                    {
                        "id": "REQ-01",
                        "version": "v1",
                        "state": "approved",
                        "file": "REQ-01-v1.md",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    reconsideration = {
        "links": [
            {
                "subject": "reconsider:DEC-1#0",
                "link": 0,
                "target": "agents-remember/260101_demo#REQ-01@v1",
                "endpoint": "resolved",
                "approvalState": "approved",
                "latestApproved": "v1",
                "trigger": None,
            }
        ]
    }
    assert leaf_worklist_resolver._requirement_endpoints_match(contract, reconsideration) is True

    # Bumping approved version in manifest invalidates currentness immediately
    manifest.write_text(
        json.dumps(
            {
                "format": "approved-requirement-corpus",
                "packets": [
                    {
                        "id": "REQ-01",
                        "version": "v1",
                        "state": "approved",
                        "file": "REQ-01-v1.md",
                    },
                    {
                        "id": "REQ-01",
                        "version": "v2",
                        "state": "approved",
                        "file": "REQ-01-v2.md",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    assert leaf_worklist_resolver._requirement_endpoints_match(contract, reconsideration) is False


def test_recompute_stale_fails_closed_on_non_kb_error_and_retains_kb_only_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = build_world(tmp_path)
    contract = load_contract(world.contract)
    wl_path = world.contract.parent / WORKLIST_FILE_NAME
    loaded = leaf_worklist(contract, persist=True)
    assert loaded is not None

    # Non-K_B incomplete (e.g. corrupt leaf task document) must fail closed, NOT reuse stale loaded
    monkeypatch.setattr(
        leaf_worklist_resolver,
        "_run_leaf_worklist",
        lambda _c: (
            {
                "state": "incomplete",
                "incomplete": [{"input": "leaf task document", "detail": "corrupt json"}],
            },
            None,
        ),
    )
    refused = leaf_worklist_resolver._recompute_stale(contract, wl_path, loaded, None, "remedy")
    assert isinstance(refused, str)
    assert "leaf task document" in refused

    # Missing K_B-only incomplete retains the readable held worklist ONLY when C, K_C,
    # header/digest, task inputs, and requirement endpoints all still match.
    monkeypatch.setattr(
        leaf_worklist_resolver,
        "_run_leaf_worklist",
        lambda _c: (
            {"state": "incomplete", "incomplete": [{"input": "K_B", "detail": "no recorded base"}]},
            None,
        ),
    )
    live_snapshot = CodeSnapshot.capture(contract.code_worktree)
    kept = leaf_worklist_resolver._recompute_stale(
        contract, wl_path, loaded, live_snapshot, "remedy"
    )
    assert isinstance(kept, leaf_worklist_resolver.ResolvedLeafWorklist)
    assert kept.document == loaded

    # If C changed while K_B is unresolvable, fallback must refuse fail-closed (no stale reuse).
    code_path = contract.code_worktree / CODE_FILE
    original_code = code_path.read_text(encoding="utf-8")
    code_path.write_text(original_code + "\n# changed C\n", encoding="utf-8")
    changed_c_snapshot = CodeSnapshot.capture(contract.code_worktree)
    refused_c = leaf_worklist_resolver._recompute_stale(
        contract, wl_path, loaded, changed_c_snapshot, "remedy"
    )
    assert isinstance(refused_c, str)
    assert "no recorded base" in refused_c
    code_path.write_text(original_code, encoding="utf-8")

    # If K_C changed while K_B is unresolvable, fallback must refuse fail-closed as well.
    assert contract.memory_worktree is not None
    extra_mem = contract.memory_worktree / "stale-kc-probe.md"
    extra_mem.write_text("# changed K_C\n", encoding="utf-8")
    refused_kc = leaf_worklist_resolver._recompute_stale(
        contract, wl_path, loaded, live_snapshot, "remedy"
    )
    assert isinstance(refused_kc, str)
    assert "no recorded base" in refused_kc
    extra_mem.unlink()


def test_stale_memory_edit_recomputes_and_cli_ingest_works_without_worklist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = build_world(tmp_path)
    contract = load_contract(world.contract)
    wl_path = world.contract.parent / WORKLIST_FILE_NAME
    initial = leaf_worklist(contract, persist=True)
    assert initial is not None

    calls = 0
    original = leaf_worklist_resolver.leaf_worklist

    def _counting(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(leaf_worklist_resolver, "leaf_worklist", _counting)

    # Editing memory candidate K_C makes the persisted worklist stale -> recompute fires
    assert contract.memory_worktree is not None
    (contract.memory_worktree / "extra-note.md").write_text("# changed K_C\n", encoding="utf-8")
    written = _write_mcp(world, tmp_path, _simple_handoff(), commit=True)
    assert written["state"] == "written", written
    assert calls == 1

    # CLI knowledge-ingest parity when knowledge-worklist.json is absent
    wl_path.unlink()
    handoff_file = tmp_path / "cli-handoff.json"
    handoff_file.write_text(json.dumps(_simple_handoff()), encoding="utf-8")
    rc = cli_main(
        [
            "knowledge-ingest",
            "--contract",
            str(world.contract),
            "--list",
            str(handoff_file),
            "--authorization-ref",
            "260928-MIK-L99",
            "--commit",
        ]
    )
    assert rc == 0
    assert not wl_path.exists()


def test_deferred_capture_and_preparsed_models_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = build_world(tmp_path)
    contract = load_contract(world.contract)
    loaded = leaf_worklist(contract, persist=True)
    assert loaded is not None

    # 1. Stale K_C fails Stage 1 BEFORE calling CodeSnapshot.capture (0 resolver captures!)
    assert contract.memory_worktree is not None
    extra = contract.memory_worktree / "stage1-trigger.md"
    extra.write_text("# trigger\n", encoding="utf-8")

    capture_calls = 0
    real_capture = CodeSnapshot.capture

    @classmethod  # type: ignore[misc]
    def _spy_capture(cls: type[CodeSnapshot], root: Path) -> CodeSnapshot:
        nonlocal capture_calls
        capture_calls += 1
        return real_capture(root)

    monkeypatch.setattr(CodeSnapshot, "capture", _spy_capture)
    resolved = leaf_worklist_resolver.resolve_leaf_worklist(contract)
    assert isinstance(resolved, leaf_worklist_resolver.ResolvedLeafWorklist)
    assert capture_calls == 0
    assert resolved.candidate_side is not None
    assert worklist_leaf._captured_candidate_side.get() is None

    # 2. Golden parity for parse_tree(tree, preparsed_models=...) including modified + non-canonical files
    preparsed = knowledge_write_route._preparsed_models_from_side(resolved.candidate_side)
    # Add a non-canonical valid JSON file (different formatting than canonical) to verify canonical check still runs
    inv_path = next((contract.memory_worktree / "knowledge/invariants").glob("*.json"))
    orig_bytes = inv_path.read_bytes()
    non_canon_bytes = (json.dumps(json.loads(orig_bytes.decode("utf-8")), indent=4) + "\n").encode(
        "utf-8"
    )
    inv_path.write_bytes(non_canon_bytes)
    rel_inv = inv_path.relative_to(contract.memory_worktree).as_posix()
    # Even if preparsed holds exact non-canonical bytes + model, parse_tree must still emit canonical problem!
    preparsed_with_noncanon = dict(preparsed)
    preparsed_with_noncanon[rel_inv] = (non_canon_bytes, preparsed[rel_inv][1])

    mem_tree = knowledge_tree_from_directory(contract.memory_worktree)
    parse_doc_calls = 0
    real_parse_document = parsed_mod.parse_document

    def _spy_parse_document(document: Any) -> Any:
        nonlocal parse_doc_calls
        parse_doc_calls += 1
        return real_parse_document(document)

    monkeypatch.setattr(parsed_mod, "parse_document", _spy_parse_document)
    with_preparsed = parsed_mod.parse_tree(mem_tree, preparsed_models=preparsed_with_noncanon)
    preparsed_doc_calls = parse_doc_calls
    parse_doc_calls = 0
    fresh = parsed_mod.parse_tree(mem_tree)
    assert with_preparsed == fresh
    assert preparsed_doc_calls < parse_doc_calls
    assert any(p.path == rel_inv and p.category == "canonical" for p in with_preparsed.problems)
    inv_path.write_bytes(orig_bytes)
    extra.unlink()


def test_parse_refused_commit_skips_worklist_and_index_and_validate_refusal_skips_questions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = build_world(tmp_path)
    wl_path = world.contract.parent / WORKLIST_FILE_NAME
    wl_path.unlink(missing_ok=True)
    mem_before = tree_bytes(world.memory)
    worklist_calls = 0
    index_calls = 0

    def _forbid_worklist(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal worklist_calls
        worklist_calls += 1
        raise AssertionError("parse-refused commit must not resolve leaf worklist")

    def _forbid_index(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal index_calls
        index_calls += 1
        raise AssertionError("parse-refused commit must not call index_before_write")

    monkeypatch.setattr(knowledge_write_route, "resolve_leaf_worklist", _forbid_worklist)
    monkeypatch.setattr(knowledge_write_route, "index_before_write", _forbid_index)
    bad_handoff = {
        "unknown_section": [],
        "entries": [{"id": "E1", "proofs": [{"test": "t.py::C.m", "facet": "f"}]}],
    }
    refused = _write_mcp(world, tmp_path, bad_handoff, commit=True)
    assert refused["state"] == "refused", refused
    assert worklist_calls == 0 and index_calls == 0
    bad_file = tmp_path / "bad-handoff.json"
    bad_file.write_text(json.dumps(bad_handoff), encoding="utf-8")
    rc = cli_main(
        [
            "knowledge-ingest",
            "--contract",
            str(world.contract),
            "--list",
            str(bad_file),
            "--authorization-ref",
            "260928-MIK-L99",
            "--commit",
        ]
    )
    assert rc == 1 and worklist_calls == 0 and index_calls == 0
    assert not wl_path.exists() and tree_bytes(world.memory) == mem_before

    # validate_tree-refused commit=True writes 0 memory files and appends 0 task-doc questions.
    monkeypatch.undo()
    dec = {
        "schema": "ar-decision/v1",
        "id": "DEC-CA5E01",
        "revision": 1,
        "status": "active",
        "context": "Choice.",
        "consequences": ["Follows."],
        "decider": "developer",
        "supersedes": [],
        "alternatives": [
            {"option": "A", "status": "chosen", "reason": "Chosen."},
            {"option": "B", "status": "rejected", "reason": "Cost.", "reconsider_when": "Cheaper."},
        ],
        "links": [{"relation": "reconsider_on", "target": BASE_INVARIANT, "alternative": 1}],
        "admission": {"criteria": ["real_alternatives"], "justification": "Weighed."},
        "origin": {"task": "260928-MIK", "leaf": "260928-MIK-L13"},
    }
    (world.memory / "knowledge/decisions").mkdir(parents=True, exist_ok=True)
    (world.memory / "knowledge/decisions/DEC-CA5E01-choice.json").write_text(
        json.dumps(dec, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    mem_before_validate = tree_bytes(world.memory)
    checked: list[tuple[str, str]] = []
    appended: list[tuple[str, str]] = []

    class _SpyQuestions:
        destination = str(world.task_root)

        def check(self, k: str, q: str) -> None:
            checked.append((k, q))

        def append(self, k: str, q: str) -> None:
            appended.append((k, q))

        def append_many(self, items: list[tuple[str, str]]) -> None:
            appended.extend(items)

    monkeypatch.setattr(
        knowledge_write_route, "TaskDocOpenQuestions", lambda **_kw: _SpyQuestions()
    )
    val_refused = _write_mcp(
        world,
        tmp_path,
        {
            "entries": [
                entry(
                    "E-VAL-FAIL",
                    target=[target("land_pair")],
                    scope=SCOPE,
                    admission={
                        "criteria": ["spans_locations"],
                        "justification": "Claims two files while realizing only one.",
                    },
                )
            ],
            "history": [
                {"subject": "reconsider:DEC-CA5E01#1", "disposition": "raise", "reason": "Revisit."}
            ],
        },
        commit=True,
    )
    assert val_refused["state"] == "refused", val_refused
    assert val_refused.get("violationsByRule"), val_refused
    assert len(checked) == 1 and appended == []
    assert tree_bytes(world.memory) == mem_before_validate


def test_append_questions_all_or_nothing_single_call_across_implementations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch = [("[k1]", "[k1] First question?"), ("[k2]", "[k2] Second question?")]

    # 1. None and UnavailableOpenQuestions refuse the whole batch with 0 appended.
    assert append_questions(None, batch) == (
        [],
        ["[k1], [k2]: no task owner to append the question to"],
    )
    assert append_questions(UnavailableOpenQuestions("owner unavailable"), batch) == (
        [],
        ["[k1], [k2]: owner unavailable"],
    )

    # 2. Protocol contract: append_questions invokes append_many once, never per-item append.
    class _Port:
        def __init__(self, refusal: str | None = None) -> None:
            self.refusal = refusal
            self.single_calls = 0
            self.batches: list[list[tuple[str, str]]] = []

        def check(self, key: str, question: str) -> str | None:
            del key, question
            return None

        def append(self, key: str, question: str) -> str | None:
            del key, question
            self.single_calls += 1
            return None

        def append_many(self, raised: list[tuple[str, str]]) -> str | None:
            self.batches.append(list(raised))
            return self.refusal

    ok_port = _Port()
    assert append_questions(ok_port, batch) == (["[k1]", "[k2]"], [])
    assert ok_port.single_calls == 0 and ok_port.batches == [batch]
    bad_port = _Port("batch refused")
    assert append_questions(bad_port, batch) == ([], ["[k1], [k2]: batch refused"])
    assert bad_port.single_calls == 0 and bad_port.batches == [batch]

    # 3. LeafQuestions -> TaskDocOpenQuestions publishes all-or-nothing in one task_doc_tool call.
    world = build_world(tmp_path / "leaf_q")
    task_root = world.root / "tasks/agents-remember/writer_case"
    task_root.mkdir(parents=True)
    leaf_doc = TaskDocument.model_validate(
        {
            "id": LEAF_ID,
            "slug": "99_leaf",
            "title": "Leaf",
            "kind": "subTask",
            "repo": "agents-remember",
            "createdAt": "2026-12-04T00:00+01:00",
            "objective": "Verify single-call batch openQuestions.",
            "openQuestions": ["Existing question?"],
        }
    )
    leaf_path = task_root / "99_leaf.json"
    leaf_path.write_text(
        leaf_doc.model_dump_json(by_alias=True, exclude_none=True), encoding="utf-8"
    )
    master_fields = leaf_doc.model_dump(by_alias=True)
    master_fields.update(
        id="260928-MIK", slug="task", kind="master", openQuestions=[], decisions=[]
    )
    write_task_doc(task_root, TaskDocument.model_validate(master_fields))
    contract_path = task_root / "series-contract.md"
    contract_path.write_text(
        contract_text(world.root, world.code, world.memory, task_root), encoding="utf-8"
    )
    cfg = McpRuntimeConfig(
        config_path=tmp_path / "settings.json",
        coordination_root=world.root,
        workspace_root=tmp_path,
        transcript_root=tmp_path / "logs",
        repositories={
            "agents-remember": RepositoryScope(repo_id="agents-remember", path=world.code)
        },
    )
    leaf_port = knowledge_write_route.LeafQuestions(load_contract(contract_path), config=cfg)
    native = open_questions.task_doc_tool
    calls: list[dict[str, Any]] = []

    def spy_task_doc(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(dict(kwargs["edit"].fields))
        return native(*args, **kwargs)

    monkeypatch.setattr(open_questions, "task_doc_tool", spy_task_doc)
    before_bytes = leaf_path.read_bytes()
    bad_appended, bad_refusals = append_questions(
        leaf_port, [("[k1]", "[k1] Valid?"), ("[k2]", "unkeyed")]
    )
    assert bad_appended == [] and len(bad_refusals) == 1 and len(calls) == 1
    assert leaf_path.read_bytes() == before_bytes

    ok_appended, ok_refusals = append_questions(leaf_port, batch)
    assert ok_appended == ["[k1]", "[k2]"] and ok_refusals == [] and len(calls) == 2
    assert len(calls[-1]["questions"]) == 2
    assert json.loads(leaf_path.read_text(encoding="utf-8"))["openQuestions"] == [
        "Existing question?",
        "[k1] First question?",
        "[k2] Second question?",
    ]
