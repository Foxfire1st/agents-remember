"""R62 rule25: the producer check reads named trees without writing or judging curation."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from agents_remember.application.knowledge_write_answer import (
    compact_write_answer,
    write_answer,
)
from agents_remember.application.knowledge_writer.handoff import (
    DEPENDENT_DEFERRAL_OP_KEYS,
    read_handoff,
    read_handoff_shapes,
)
from agents_remember.cli.__main__ import main
from agents_remember.models.knowledge.effect import ADMITTED_EFFECT_LABELS, EffectLabel
from agents_remember.models.tokens import count_response_tokens
from agents_remember.models.tools.knowledge_responses import KnowledgeWriteResponse
from agents_remember.models.tools.tool_answer import bound_for
from knowledge_writer_test_support import (
    BASE_INVARIANT,
    CODE_FILE,
    TEST_FILE,
    build_world,
    commit_all,
    entry,
    git,
    target,
    write,
)
from pydantic import TypeAdapter


def _invoke(world, document, capsys, *, memory=False, tree="HEAD"):
    listed = world.root / "producer-list.json"
    listed.write_text(json.dumps(document))
    args = ["handoff-check", str(listed), "--code", str(world.code), "--tree", tree]
    if memory:
        args += ["--memory", str(world.memory)]
    return _invoke_cli(args, capsys)


def _invoke_cli(args, capsys):
    try:
        status = main(args)
    except SystemExit as error:
        status = error.code
    captured = capsys.readouterr()
    return status, captured.out + captured.err


def _producer():
    return [entry("P-1", target=[target("land_pair")])]


def test_clean_producer_does_not_need_curator_admission(tmp_path, capsys) -> None:
    world = build_world(tmp_path)
    status, text = _invoke(world, _producer(), capsys)
    assert status == 0, text
    assert text == (
        "handoff-check: clean\nfired link: checked by the writer\nrecord links: not run\n"
    )


def test_handoff_check_rejects_worklist_input(tmp_path, capsys) -> None:
    world = build_world(tmp_path)
    listed = world.root / "producer-list.json"
    listed.write_text(json.dumps(_producer()))
    worklist = world.root / "worklist.json"
    worklist.write_text("[]")
    status, text = _invoke_cli(
        [
            "handoff-check",
            str(listed),
            "--code",
            str(world.code),
            "--tree",
            "HEAD",
            "--worklist",
            str(worklist),
        ],
        capsys,
    )
    assert status == 2, text
    assert text.splitlines()[-1] == (
        f"agents-remember: error: unrecognized arguments: --worklist {worklist}"
    )
    assert "handoff-check: clean" not in text.splitlines()


@pytest.mark.parametrize("defect", ["rationale", "symbol", "target-shape", "last-entry"])
def test_each_producer_shape_and_target_problem_is_named(tmp_path, capsys, defect) -> None:
    world = build_world(tmp_path)
    items = _producer()
    if defect == "rationale":
        items[0]["target"][0]["rationale"] = ""
    elif defect == "symbol":
        items[0]["target"][0]["locator"]["value"] = "absent_symbol"
    elif defect == "target-shape":
        items[0]["target"] = ["not a target"]
    else:
        items.extend(entry(f"P-{n}", target=[target("land_pair")]) for n in range(2, 15))
        items[-1]["target"][0]["path"] = "missing.py"
    status, text = _invoke(world, items, capsys)
    assert status == 1, text
    assert ("P-14" if defect == "last-entry" else "P-1") in text


@pytest.mark.parametrize("spelling", ["pytest", "mapping", "bare"])
def test_writer_proof_spellings_and_bare_test_file(tmp_path, capsys, spelling) -> None:
    world = build_world(tmp_path)
    proof = f"{TEST_FILE}::LandingTests::test_pair_lands_together"
    if spelling == "mapping":
        proof = {"path": TEST_FILE, "symbol": "LandingTests.test_pair_lands_together"}
    elif spelling == "bare":
        proof = TEST_FILE
    items = _producer()
    items[0]["proofs"] = [{"test": proof, "facet": "The pair stays together."}]
    status, text = _invoke(world, items, capsys)
    assert status == (1 if spelling == "bare" else 0), text
    if spelling == "bare":
        assert "test reference" in text


def test_range_proof_uses_writer_one_case_resolution(tmp_path, capsys) -> None:
    world = build_world(tmp_path)
    path = "pkg/cases.test.tsx"
    write(
        world.code,
        {
            path: "import {it} from 'vitest';\nit.each([1, 2])('case %s', n => {\n  expect(n).toBeDefined();\n});\n"
        },
    )
    commit_all(world.code, "test case")
    items = _producer()
    items[0]["proofs"] = [
        {
            "test": {"path": path, "locator": {"kind": "line_range", "start": 2, "end": 4}},
            "facet": "Each case runs.",
        }
    ]
    status, text = _invoke(world, items, capsys)
    assert status == 0, text
    items[0]["proofs"][0]["test"]["locator"]["start"] = 3
    status, text = _invoke(world, items, capsys)
    assert status == 1, text
    assert "case" in text


def test_repoint_checks_shape_and_new_target_but_not_fired_link_judgment(tmp_path, capsys) -> None:
    world = build_world(tmp_path)
    row = {
        "subject": "DEC-NOTSTORED",
        "disposition": "still_rejected",
        "reason": "Only the new target is checked here.",
        "repoint": [
            {"link": 0, "path": CODE_FILE, "locator": {"kind": "symbol", "value": "land_pair"}}
        ],
    }
    document = {"entries": _producer(), "history": [row]}
    status, text = _invoke(world, document, capsys)
    assert status == 0, text
    assert "fired link: checked by the writer" in text.splitlines()
    row["repoint"][0]["path"] = "gone.py"
    status, text = _invoke(world, document, capsys)
    assert status == 1, text
    assert "repoint" in text


def test_record_links_need_memory_and_an_unretired_record(tmp_path, capsys) -> None:
    world = build_world(tmp_path)
    record = {
        "key": "doc",
        "kind": "dependent",
        "slug": "landing",
        "fields": {"document": CODE_FILE, "stands_on": [{"kind": "record", "id": BASE_INVARIANT}]},
    }
    document = {"entries": _producer(), "records": [record]}
    status, text = _invoke(world, document, capsys)
    assert status == 1, text
    assert "record links: not run" in text
    status, text = _invoke(world, document, capsys, memory=True)
    assert status == 0, text
    stored = next((world.memory / "knowledge/invariants").glob("*.json"))
    raw = json.loads(stored.read_text())
    raw["status"] = "retired"
    stored.write_text(json.dumps(raw))
    status, text = _invoke(world, document, capsys, memory=True)
    assert status == 1, text
    assert "retired" in text
    record["fields"]["stands_on"][0]["id"] = "INV-MISSING"
    status, text = _invoke(world, document, capsys, memory=True)
    assert status == 1, text
    assert "INV-MISSING" in text


@pytest.mark.parametrize("field", ["weakness", "document", "file-link", "anchor-link", "cover"])
def test_every_candidate_bearing_field_is_checked(tmp_path, capsys, field) -> None:
    world = build_world(tmp_path)
    anchor: dict[str, Any] = {
        "path": CODE_FILE,
        "locator": {"kind": "symbol", "value": "land_pair"},
    }
    changed: dict[str, Any]
    if field == "cover":
        cover = {"id": "RLZ-BASE01", **anchor}
        document = {
            "entries": _producer(),
            "history": [
                {
                    "subject": BASE_INVARIANT,
                    "disposition": "moved",
                    "reason": "The place is named.",
                    "covers": [cover],
                }
            ],
        }
        changed = cover
    else:
        fields: dict[str, Any] = (
            {"anchor": anchor} if field == "weakness" else {"document": CODE_FILE, "stands_on": []}
        )
        if field == "file-link":
            fields["stands_on"] = [{"kind": "file", "path": CODE_FILE}]
            changed = fields["stands_on"][0]
        elif field == "anchor-link":
            fields["stands_on"] = [{"kind": "anchor", "anchor": anchor}]
            changed = anchor
        else:
            changed = anchor if field == "weakness" else fields
        document = {
            "entries": _producer(),
            "records": [
                {
                    "key": "R-1",
                    "kind": "weakness" if field == "weakness" else "dependent",
                    "slug": "place",
                    "fields": fields,
                }
            ],
        }
    status, text = _invoke(world, document, capsys)
    assert status == 0, text
    changed["document" if field == "document" else "path"] = "missing.py"
    status, text = _invoke(world, document, capsys)
    assert status == 1, text
    assert "missing.py" in text


def test_checks_use_the_named_tree_not_the_working_files(tmp_path, capsys) -> None:
    world = build_world(tmp_path)
    old = git(world.code, "rev-parse", "HEAD")
    write(world.code, {CODE_FILE: "def replacement():\n    return True\n"})
    commit_all(world.code, "replace function")
    status, text = _invoke(world, _producer(), capsys, tree=old)
    assert status == 0, text
    status, text = _invoke(world, _producer(), capsys)
    assert status == 1, text


def test_command_writes_no_memory_runtime_or_git_bytes(tmp_path, capsys) -> None:
    world = build_world(tmp_path)
    listed = world.root / "producer-list.json"
    listed.write_text(json.dumps(_producer()))
    runtime = tmp_path / "coordination-runtime"
    runtime.mkdir()
    (runtime / "sentinel").write_bytes(b"unchanged")

    def snapshot():
        return {
            str(p.relative_to(tmp_path)): hashlib.sha256(p.read_bytes()).hexdigest()
            for root in (world.code, world.memory, world.task_root, runtime)
            for p in root.rglob("*")
            if p.is_file()
        }

    before = snapshot()
    with (
        patch(
            "agents_remember.application.knowledge_writer.code_anchors.CodeSnapshot.capture",
            side_effect=AssertionError("capture writes tree objects"),
        ),
        patch(
            "agents_remember.application.knowledge_writer.memory_state.MemoryState.load",
            side_effect=AssertionError("writer base cache forbidden"),
        ),
        patch(
            "agents_remember.application.knowledge_writer.writer.write_knowledge",
            side_effect=AssertionError("writer forbidden"),
        ),
    ):
        status, text = _invoke(world, _producer(), capsys, memory=True)
    assert status == 0, text
    assert snapshot() == before


def test_invocation_error_returns_two(tmp_path, capsys) -> None:
    world = build_world(tmp_path)
    status, text = _invoke(world, _producer(), capsys, tree="no-such-tree")
    assert status == 2, text


@pytest.mark.parametrize("bad_key", sorted(DEPENDENT_DEFERRAL_OP_KEYS))
@pytest.mark.parametrize("with_fields", [True, False])
@pytest.mark.parametrize("reader", [read_handoff, read_handoff_shapes])
def test_top_level_deferral_key_on_dependent_emits_self_correcting_refusal(
    bad_key: str, with_fields: bool, reader
) -> None:
    record: dict[str, Any] = {
        "key": "dep-1",
        "kind": "dependent",
        "id": "DPD-AAA111",
        bad_key: {"reason": "deferred"},
    }
    if with_fields:
        record["fields"] = {"document": CODE_FILE, "stands_on": []}
    _, problems = reader({"records": [record]})
    by_where = {p.where: p.message for p in problems}
    assert f"records[1].{bad_key}" in by_where
    message = by_where[f"records[1].{bad_key}"]
    assert f"move '{bad_key}' inside 'fields'" in message
    assert "combine 'confirmed' + 'stands_on'" in message
    assert not any("unknown record key(s)" in p.message for p in problems)


def test_unknown_record_keys_still_reported_for_non_deferral_and_non_dependent() -> None:
    _, dep_problems = read_handoff(
        {
            "records": [
                {
                    "key": "dep-1",
                    "kind": "dependent",
                    "id": "DPD-AAA111",
                    "fields": {"document": CODE_FILE, "stands_on": []},
                    "extraKey": 1,
                }
            ]
        }
    )
    assert any("unknown record key(s) ['extraKey']" in p.message for p in dep_problems)

    _, inv_problems = read_handoff(
        {
            "records": [
                {
                    "key": "inv-1",
                    "kind": "invariant",
                    "slug": "sample",
                    "fields": {"title": "Sample", "statement": "Holds."},
                    "redefer": [],
                }
            ]
        }
    )
    assert any("unknown record key(s) ['redefer']" in p.message for p in inv_problems)
    assert not any("move 'redefer' inside 'fields'" in p.message for p in inv_problems)


def test_history_because_bare_string_emits_list_refusal() -> None:
    _, problems = read_handoff(
        {
            "history": [
                {
                    "subject": BASE_INVARIANT,
                    "disposition": "changed",
                    "reason": "Updated anchor.",
                    "because": "DEC-AAA111",
                }
            ]
        }
    )
    assert any(
        p.where == "history[1]"
        and "'because' is a list" in p.message
        and "never a bare string" in p.message
        for p in problems
    )


def test_curator_handoff_ingestion_doc_history_example_parses_cleanly() -> None:
    doc_path = (
        Path(__file__).resolve().parents[2]
        / "skills/l-01-agent-lifecycles/templates/curator-handoff-ingestion.md"
    )
    text = doc_path.read_text(encoding="utf-8")
    after_marker = text.split("Minimal valid `history[]` entry", 1)[1]
    match = re.search(r"```json\s*(\{.*?\})\s*```", after_marker, re.DOTALL)
    assert match is not None
    raw_json = (
        match.group(1)
        .replace("INV-...", "INV-AAA111")
        .replace("RLZ-...", "RLZ-AAA111")
        .replace("DEC-...", "DEC-AAA111")
    )
    row = json.loads(raw_json)
    assert row["effect"] in ADMITTED_EFFECT_LABELS
    assert TypeAdapter(EffectLabel).validate_python(row["effect"]) == row["effect"]
    parsed, problems = read_handoff({"history": [row]})
    assert problems == []
    assert parsed is not None
    assert len(parsed.rows) == 1
    assert parsed.rows[0].effect == row["effect"]


def test_curator_handoff_ingestion_single_read_budget_skeleton_and_commit_guidance() -> None:
    repo = Path(__file__).resolve().parents[2]
    canonical = repo / "skills/l-01-agent-lifecycles/templates/curator-handoff-ingestion.md"
    packaged = (
        repo / "mcp/src/agents_remember/package_data/runtime/skills/l-01-agent-lifecycles/"
        "templates/curator-handoff-ingestion.md"
    )
    raw_bytes = canonical.read_bytes()
    assert raw_bytes == packaged.read_bytes()
    assert len(raw_bytes) <= 36 * 1024, f"raw size {len(raw_bytes)} exceeds 36 KiB"
    text = raw_bytes.decode("utf-8")
    formatted = "".join(
        f"{idx}: {line}" for idx, line in enumerate(text.splitlines(keepends=True), 1)
    )
    assert len(formatted.encode("utf-8")) <= 42 * 1024, (
        f"formatted size {len(formatted.encode('utf-8'))} exceeds 42 KiB single-read cap"
    )

    # Top-of-file quick-reference skeleton stays above Minimal valid history[] and parses cleanly.
    assert text.index("## Quick-reference handoff skeleton") < text.index(
        "Minimal valid `history[]` entry"
    )
    skeleton_sec = text.split("## Quick-reference handoff skeleton", 1)[1].split(
        "## Curator-authored semantic scope", 1
    )[0]
    match = re.search(r"```json\s*(\{.*?\})\s*```", skeleton_sec, re.DOTALL)
    assert match is not None
    sample = (
        match.group(1)
        .replace("DPD-...", "DPD-AAA111")
        .replace("INV-...", "INV-AAA111")
        .replace("RLZ-...", "RLZ-AAA111")
        .replace("DEC-...", "DEC-AAA111")
    )
    parsed, problems = read_handoff(json.loads(sample))
    assert problems == [], problems
    assert len(parsed.entries) == 1 and len(parsed.records) == 2 and len(parsed.rows) == 2
    assert "stands_on_patch" in parsed.records[0].fields
    assert parsed.records[1].keep == (
        "title",
        "applicability",
        "conditions",
        "exclusions",
        "admission",
    )

    # Direct atomic commit: true default and refusal precision across curation/ingest/ingestion docs.
    curation = (repo / "skills/l-01-agent-lifecycles/operations/curation.md").read_text(
        encoding="utf-8"
    )
    ingest = (
        repo / "skills/l-01-agent-lifecycles/reference/curator/knowledge-ingest.md"
    ).read_text(encoding="utf-8")
    assert "`commit: true` directly when ready" in curation
    assert "directly with `commit: true` when your handoff is ready" in ingest
    assert "Plan with `commit: false` until the plan returns without refusals" not in ingest
    assert "writes no memory file on refusal" in ingest
    assert "writes nothing on refusal" not in ingest
    assert "directly with `commit: true` when your handoff is ready" in text
    assert "writes no memory file on refusal" in text
    assert "writes nothing on refusal" not in text
    assert (
        "Updating any existing base `DEC-*`/facet record in `records[]` requires a matching "
        "`history[]` row (`changed`/`retired`) in the same handoff." in skeleton_sec
    )


def _assert_in_order(text: str, markers: tuple[str, ...]) -> None:
    pos = -1
    for marker in markers:
        idx = text.find(marker, pos + 1)
        assert idx != -1, f"missing or out-of-order marker: {marker!r}"
        pos = idx


def _load_synced_doc(rel: str) -> str:
    repo = Path(__file__).resolve().parents[2]
    canonical = repo / "skills/l-01-agent-lifecycles" / rel
    packaged = (
        repo / "mcp/src/agents_remember/package_data/runtime/skills/l-01-agent-lifecycles" / rel
    )
    raw = canonical.read_bytes()
    assert raw == packaged.read_bytes(), f"stale packaged copy: {rel}"
    return raw.decode("utf-8")


def test_coherence_ordering_pins_closeout_ready_sequence() -> None:
    curation = _load_synced_doc("operations/curation.md")
    ingestion = _load_synced_doc("templates/curator-handoff-ingestion.md")
    coherence = _load_synced_doc("reference/curator/coherence-judgments.md")
    _load_synced_doc("reference/curator/knowledge-ingest.md")

    # Retired prepare-before-MQC and unconditional post-validate MQC traps stay absent.
    assert "publish coherence before closing MQC" not in curation
    assert "publish coherence before closing MQC" not in ingestion
    assert "publish coherence before closing MQC" not in coherence
    assert "before running the closing `memory_quality_check`" not in ingestion
    assert (
        "follow `publish` and `validate` directly with the closing `memory_quality_check`"
        not in coherence
    )

    # Exact MQC -> coherence -> validate(closeoutReady: true) sequence across all three docs.
    _assert_in_order(
        curation,
        (
            "rerun until `curatorActionableCount=0` + `qualityChecklistStatus=ready-for-closeout`",
            "On `checklistStatus=coherence-required`, run `curator_coherence` `prepare`->`publish` (1/candidate or empty)->`validate` before closeout",
            "write -> `memory_quality_check` -> coherence; stop at `validate` `closeoutReady: true` unless changed.",
        ),
    )
    _assert_in_order(
        ingestion,
        (
            "After `knowledge_write` (`commit: true`), run `memory_quality_check`",
            "skip redundant standalone `knowledge_integrity_check`",
            '`qualityChecklistStatus="ready-for-closeout"`',
            '`checklistStatus="coherence-required"`',
            "`curator_coherence` `prepare` -> `publish` -> `validate`",
            'Once `validate` returns `state="valid"` and `closeoutReady: true`, stop without re-running `memory_quality_check`',
        ),
    )
    _assert_in_order(
        coherence,
        (
            "Run `memory_quality_check` after `knowledge_write` (`commit: true`) first",
            '`qualityChecklistStatus="ready-for-closeout"`',
            '`checklistStatus="coherence-required"`',
            "`curator_coherence` `prepare` -> `publish` -> `validate`",
            'Once `validate` returns `state="valid"` and `closeoutReady: true`, stop without re-running `memory_quality_check` or `knowledge_integrity_check`',
        ),
    )


def test_shorthand_docs_pin_stands_on_patch_keep_and_digest() -> None:
    ingestion = _load_synced_doc("templates/curator-handoff-ingestion.md")
    coherence = _load_synced_doc("reference/curator/coherence-judgments.md")

    retired_digest_key = "expected_" + "candidate_set_digest"
    assert retired_digest_key not in ingestion
    assert retired_digest_key not in coherence

    for token in (
        "stands_on_patch",
        '"keep_unchanged": true',
        "mutually exclusive",
        "standsOnTargets",
        "DPD-*.json",
        "re-captures every kept, added, and updated target live at C",
        '"keep": [...]',
        "`invariant` allowlist:",
        "`family` allowlist:",
        "unkeepable identity/lifecycle/status fields",
        "every non-empty keepable base field",
        "unfilled_curation_scope",
    ):
        assert token in ingestion, token

    shorthand_sec = coherence.split(
        "### Binding shorthand (`expected_prepared_binding_digest`)", 1
    )[1]
    for token in (
        "expected_prepared_binding_digest",
        "preparedBindingDigest",
        "recomputes `preparedBindingDigest` against both the artifact and live workspace state",
        "accepted only on `publish`",
    ):
        assert token in shorthand_sec, token
    shorthand_match = re.search(r"```json\s*(\{.*?\})\s*```", shorthand_sec, re.DOTALL)
    assert shorthand_match is not None
    shorthand_payload = json.loads(shorthand_match.group(1))
    assert shorthand_payload["action"] == "publish"
    assert "expected_prepared_binding_digest" in shorthand_payload
    assert shorthand_payload["judgments"] == []


@pytest.mark.parametrize(
    "rel",
    [
        "templates/curator-brief.md",
        "reference/curator/worklist.md",
        "reference/knowledge/use.md",
    ],
)
def test_brief_worklist_and_use_pin_post_validate_stop_without_closing_mqc(rel: str) -> None:
    body = _load_synced_doc(rel)
    assert "publish coherence before closing MQC" not in body
    assert "run only the closing `memory_quality_check`" not in body
    assert (
        "follow `publish`/`validate` directly with the closing `memory_quality_check`" not in body
    )
    _assert_in_order(
        body,
        (
            "after `knowledge_write(commit: true)`"
            if rel != "reference/curator/worklist.md"
            else "After `knowledge_write(commit: true)`",
            "`memory_quality_check`",
            '`qualityChecklistStatus="ready-for-closeout"`',
            '`checklistStatus="coherence-required"`',
            "`curator_coherence` `prepare` -> `publish` -> `validate`",
            'once `validate` returns `state="valid"` and `closeoutReady: true`, stop without re-running `memory_quality_check` or `knowledge_integrity_check`',
        ),
    )


def test_evidence_summary_preserves_entry_id_full_long_spelling_class_detail_and_next_action() -> (
    None
):
    long_test = (
        "mcp/tests/test_detached_external_spawner.py::TestDetachedExternalSpawnerConfirmation::"
        "test_confirmation_requires_detached_session_without_truncating_this_long_symbol_name"
    )
    class_test = (
        "mcp/tests/test_detached_external_spawner.py::TestDetachedExternalSpawnerConfirmation"
    )
    base = {
        "state": "written",
        "owner": "260101-DEMO-L1",
        "memoryRoot": "/tmp/memory",
        "codeTree": "a" * 40,
        "authorization": "260101-DEMO-L1",
        "records": [],
        "entries": [],
        "historyRows": [],
        "carried": [],
        "requirementEndpoints": [],
        "problems": [],
        "violations": [],
        "notes": [],
        "provisionalIds": False,
        "plannedBeforeRefusal": 0,
        "written": [],
        "removed": [],
    }
    doc = {
        **base,
        "evidence": [
            {
                "entry": "E-CLS",
                "evidence": [class_test],
                "storedIn": ["INV-AAA001"],
                "tests": [
                    {
                        "test": class_test,
                        "state": "needs_facet",
                        "detail": "names a class, not a test method",
                    },
                    {"test": long_test, "state": "needs_facet", "detail": "the test resolves at C"},
                ],
            }
        ],
    }
    whole = write_answer(doc, "/tmp/report.json", None)
    KnowledgeWriteResponse.model_validate(whole)
    compact = compact_write_answer(whole)
    ev = compact["evidenceSummary"]
    assert ev["missingSamples"] == [
        {
            "entryId": "E-CLS",
            "test": class_test,
            "state": "needs_facet",
            "detail": "names a class, not a test method",
        },
        {"entryId": "E-CLS", "test": long_test, "state": "needs_facet"},
    ]
    assert "names a class, not a test method" in ev["nextAction"] and "E-CLS" in ev["nextAction"]
    assert count_response_tokens(compact) <= bound_for("knowledge_write")

    unres = write_answer(
        {
            **base,
            "evidence": [
                {
                    "entry": "E-UNR",
                    "evidence": ["tests/test_missing.py"],
                    "storedIn": ["INV-AAA001"],
                    "tests": [
                        {
                            "test": "tests/test_missing.py",
                            "state": "unresolvable",
                            "detail": "no test",
                        }
                    ],
                }
            ],
        },
        "/tmp/report.json",
        None,
    )["evidenceSummary"]
    assert unres["missingSamples"] == [
        {"entryId": "E-UNR", "test": "tests/test_missing.py", "state": "unresolvable"}
    ]
    assert "unresolvable:" in unres["nextAction"] and "E-UNR" in unres["nextAction"]

    clean = write_answer(
        {
            **base,
            "evidence": [
                {
                    "entry": "E-OK",
                    "evidence": [long_test],
                    "storedIn": ["INV-AAA001"],
                    "tests": [{"test": long_test, "state": "proof_written", "detail": "proof"}],
                }
            ],
        },
        "/tmp/report.json",
        None,
    )["evidenceSummary"]
    assert "missingSamples" not in clean and "nextAction" not in clean
