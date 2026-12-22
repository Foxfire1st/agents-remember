"""MIK-R12: the curator writer creates and updates every knowledge kind as validated files.

Every test runs against real Git repositories (:mod:`knowledge_writer_test_support`): anchors are
resolved at the code candidate tree C, and the memory worktree's ``HEAD`` is the base a revision and a
history row's ``before`` anchor are read from.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import pytest
from agents_remember.application import knowledge_write_route as write_body
from agents_remember.application.knowledge_writer import Owner, WriteRequest
from agents_remember.application.knowledge_writer.handoff import read_handoff, read_handoff_shapes
from agents_remember.cli import knowledge_bootstrap, knowledge_write_route
from agents_remember.cli.__main__ import main
from agents_remember.cli.knowledge_write_route import run_wave_write
from agents_remember.memory_quality.knowledge_validator import (
    CodeDirectory,
    KnowledgeValidationError,
    knowledge_tree_from_directory,
    knowledge_tree_from_git,
    require_valid_commit,
    validate_tree,
)
from agents_remember.models.knowledge_files import Anchor, parse_document_text
from agents_remember.models.knowledge_files.history import InvariantRow
from agents_remember.worktrees.worktree_contract import load_contract
from knowledge_writer_test_support import (
    ADMISSION,
    BASE_FAMILY,
    BASE_INVARIANT,
    BASE_REALIZATION,
    CODE,
    CODE_FILE,
    LEAF_ID,
    SCOPE,
    TASK_ID,
    TEST_FILE,
    World,
    build_crossing_world,
    build_world,
    commit_all,
    entry,
    git,
    read_json,
    target,
    tree_bytes,
    write,
)
from writer_worklist_test_support import write_knowledge

OWNER = Owner(task=TASK_ID, kind="leaf", id=LEAF_ID)
TEST_ID = f"{TEST_FILE}::LandingTests::test_pair_lands_together"


def test_producer_shape_check_does_not_admit_a_partial_curator_input(tmp_path: Path) -> None:
    world = build_world(tmp_path)
    producer = [entry("P-1", target=[target("land_pair")])]
    _, shape_problems = read_handoff_shapes(producer)
    assert shape_problems == []
    _, intake_problems = read_handoff(producer)
    assert any("scope" in problem.message for problem in intake_problems)
    assert any("admission" in problem.message for problem in intake_problems)
    before = tree_bytes(world.memory)
    report = _write(world, producer)
    assert report.refused, report.render()
    assert tree_bytes(world.memory) == before


@pytest.mark.parametrize("defect", ["rationale", "locator", "evidence", "proof"])
def test_producer_and_writer_keep_identical_field_refusals(defect: str) -> None:
    authored = entry("P-1", target=[target("land_pair")], scope=SCOPE, admission=ADMISSION)
    if defect == "rationale":
        authored["target"][0]["rationale"] = ""
    elif defect == "locator":
        authored["target"][0]["locator"] = {"kind": "unrecognized"}
    elif defect == "evidence":
        authored["evidence"] = 42
    else:
        authored["proofs"] = [{"test": TEST_FILE, "facet": "A bare file is not a case."}]
    _, shape_problems = read_handoff_shapes([authored])
    _, intake_problems = read_handoff([authored])
    assert shape_problems
    assert [problem.render() for problem in shape_problems] == [
        problem.render() for problem in intake_problems
    ]


def _write(world: World, document: Any, *, commit: bool = True, worklist: Any = None):
    return write_knowledge(
        WriteRequest(
            memory_root=world.memory,
            code_root=world.code,
            owner=OWNER,
            handoff_path="notes/handoff.json",
            document=document,
            commit=commit,
            worklist=worklist,
        )
    )


def _decision(key: str = "D-1", **fields: Any) -> dict[str, Any]:
    return {
        "key": key,
        "kind": "decision",
        "entry": "A-1",
        "slug": "pair-landing",
        "fields": {
            "context": "A landing needs both halves.",
            "alternatives": [
                {"option": "Land together", "status": "chosen", "reason": "One pair."},
                {
                    "option": "Land apart",
                    "status": "rejected",
                    "reason": "Drift.",
                    "reconsider_when": "Never.",
                },
            ],
            "consequences": ["One pair per leaf."],
            "decider": "developer",
            "supersedes": [],
            "admission": {"criteria": ["real_alternatives"], "justification": "Two designs."},
            "links": [{"relation": "constrains", "target": "handoff:A-1"}],
            **fields,
        },
    }


def _conforming() -> dict[str, Any]:
    return {
        "entries": [
            entry(
                "A-1",
                kind="decision",
                target=[target("land_pair", role="primary-authority")],
                evidence=f"pytest {TEST_ID}",
                scope=SCOPE,
                admission=ADMISSION,
                proofs=[{"test": TEST_ID, "facet": "a pair lands as one value"}],
            )
        ],
        "records": [_decision()],
    }


def _record_path(world: World, directory: str) -> str:
    (found,) = sorted((world.memory / "knowledge" / directory).glob("*.json"))
    return found.relative_to(world.memory).as_posix()


def _new_invariant_path(world: World) -> str:
    found = [
        path
        for path in sorted((world.memory / "knowledge/invariants").glob("*.json"))
        if BASE_INVARIANT not in path.name
    ]
    return found[0].relative_to(world.memory).as_posix()


def test_a_decision_a_realization_and_a_tested_evidence_produce_validated_files(
    tmp_path: Path,
) -> None:
    """The packet's conforming example: a decision record, a realization, a proof; all valid."""

    world = build_world(tmp_path)
    report = _write(world, _conforming())
    assert report.state == "written", report.render()
    decision = read_json(world.memory, _record_path(world, "decisions"))
    invariant_id = decision["links"][0]["target"]
    assert decision["origin"]["handoff"]["evidence"] == [f"pytest {TEST_ID}"]
    sidecar = read_json(world.memory, f"onboarding/{CODE_FILE}.json")
    (realization,) = [one for one in sidecar["realizes"] if one["invariant"] == invariant_id]
    assert realization["anchor"]["blob"] == git(world.code, "rev-parse", f"HEAD:{CODE_FILE}")
    body = "".join(CODE.splitlines(keepends=True)[3:6]).encode()
    assert realization["anchor"]["content"] == f"sha256:{hashlib.sha256(body).hexdigest()}"
    assert realization["origin"] == {"leaf": LEAF_ID, "handoffEntry": "A-1"}
    (proof,) = read_json(world.memory, f"onboarding/{TEST_FILE}.json")["proves"]
    assert proof["invariant"] == invariant_id
    assert proof["anchor"]["locator"]["name"] == "LandingTests.test_pair_lands_together"
    assert proof["facet"] == "a pair lands as one value"
    (evidence,) = report.evidence
    assert [test.state for test in evidence.tests] == ["proof_written"]
    base = knowledge_tree_from_git(world.memory, "HEAD")
    validation = validate_tree(
        knowledge_tree_from_directory(world.memory),
        bases=(base,),
        code=CodeDirectory("code", world.code),
    )
    assert validation.ok, validation.render()


def _every_kind(world: World) -> dict[str, Any]:
    facets = {
        "incident": {
            "occurrence": "A leaf landed half a pair.",
            "observed_at": "260101-OLD-L1",
            "observed_effect": "Memory lagged code.",
            "detection": "The closeout gate.",
            "cause": "A manual push.",
            "cause_uncertainty": "Low.",
            "applicability": "unresolved",
            "links": [{"relation": "violated", "target": BASE_INVARIANT}],
        },
        "assumption": {"proposition": "Git is available.", "basis": "Every worktree is Git."},
        "limitation": {"limited": "Landing", "boundary": "Local only.", "unsupported": ["Remote"]},
        "failure_mode": {
            "failure": "Half landing.",
            "condition": "A crash.",
            "observable_effect": "Lag.",
        },
        "scenario": {
            "situation": "A leaf closes.",
            "preconditions": ["Clean tree."],
            "outcome": "One pair.",
        },
        "diagnostic": {
            "condition": "Lagging memory.",
            "signal": "The ledger row.",
            "interpretation": "A half landing.",
            "interpretation_limit": "Not for crossings.",
        },
        "term": {"term": "pair", "definition": "Code and memory commits.", "scope": "Landing."},
    }
    records: list[dict[str, object]] = [
        {
            "key": f"R-{kind}",
            "kind": kind,
            "slug": kind.replace("_", "-"),
            "fields": {"links": [], **fields},
        }
        for kind, fields in facets.items()
    ]
    records.append(_decision())
    records.append(
        {
            "key": "F-1",
            "kind": "family",
            "slug": "pairing",
            "fields": {
                "title": "Pairing",
                "guarantee": "Every landing is paired.",
                "members": ["handoff:A-1", BASE_INVARIANT],
                "routes": ["pkg"],
                "admission": {"criteria": ["joint_guarantee"], "justification": "Joint."},
            },
        }
    )
    write(world.code, {CODE_FILE: "# a moved definition\n\n" + CODE})
    return {
        "entries": _conforming()["entries"],
        "records": records,
        "history": [
            {
                "subject": BASE_INVARIANT,
                "disposition": "moved",
                "reason": "Two lines were added above it.",
                "covers": [BASE_REALIZATION],
            },
            {
                "subject": BASE_FAMILY,
                "disposition": "no_impact",
                "reason": "Its member moved; the guarantee holds.",
                "examined": [BASE_INVARIANT],
            },
        ],
    }


def _ingest(world: World, listed: Path, *extra: str) -> int:
    worklist = world.contract.parent / "knowledge-worklist.json"
    if not worklist.exists():
        worklist.write_text(json.dumps({"items": []}), encoding="utf-8")
    argv = ["knowledge-ingest", "--contract", str(world.contract), "--list", str(listed)]
    return main([*argv, "--authorization-ref", "curator", "--json", *extra])


def test_the_command_line_round_trips_every_kind(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], subtests: pytest.Subtests
) -> None:
    """``knowledge-ingest`` on converted memory writes all ten record kinds, entries and rows."""

    world = build_world(tmp_path)
    listed = world.task_root / "notes" / "handoff.json"
    write(listed.parent, {"handoff.json": json.dumps(_every_kind(world))})
    assert _ingest(world, listed, "--commit") == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["state"] == "written", printed
    assert printed["writeManifest"]["written"]
    kinds = {record["kind"] for record in printed["records"]}
    assert kinds == {
        "invariant",
        "family",
        "decision",
        "incident",
        "assumption",
        "limitation",
        "failure_mode",
        "scenario",
        "diagnostic",
        "term",
    }
    for record in printed["records"]:
        document = parse_document_text((world.memory / record["path"]).read_text())
        assert document.to_document()["origin"]["handoff"]["path"] == "notes/handoff.json"
    history = read_json(world.memory, f"knowledge/history/{LEAF_ID}.json")
    rows = {row["subject"]: row for row in history["rows"]}
    moved = InvariantRow.model_validate(rows[BASE_INVARIANT])
    (cover,) = moved.covers
    sidecar = read_json(world.memory, f"onboarding/{CODE_FILE}.json")
    written = next(one for one in sidecar["realizes"] if one["id"] == BASE_REALIZATION)
    assert isinstance(cover.after, Anchor) and cover.after != cover.before
    assert cover.after.to_document() == {**written["anchor"], "path": CODE_FILE}
    assert written["anchor"]["blob"] == git(world.code, "hash-object", CODE_FILE)
    assert rows[BASE_FAMILY]["examined"] == [{"id": BASE_INVARIANT, "revision": 1}]
    assert _ingest(world, listed, "--commit") == 0
    capsys.readouterr()
    # MIK-R26 rule 3: the leaf's ingest, run twice, made no dataset. The writer works on the files
    # of the memory tree, and the retired per-leaf baseline and candidate directory does not
    # exist. The one SQLite file is the coordination root's shared read index, which the briefs
    # written after a committed write read; it is a cache keyed by memory tree,
    # not a dataset of the leaf.
    index_cache = world.root / "runtime" / "knowledge-index"
    datasets = [
        path.relative_to(tmp_path).as_posix()
        for path in sorted(tmp_path.rglob("*"))
        if path.is_file()
        and path.read_bytes()[:16] == b"SQLite format 3\x00"
        and index_cache not in path.parents
    ]
    assert datasets == []
    _assert_writer_contracts_and_refresh_opt_out(tmp_path, subtests)
    assert not list(tmp_path.rglob("provider-runtime"))


def test_a_rerun_of_the_same_list_writes_the_same_files_with_the_same_ids(tmp_path: Path) -> None:
    world = build_world(tmp_path)
    document = _every_kind(world)
    first = _write(world, document)
    before = tree_bytes(world.memory)
    second = _write(world, document)
    assert first.state == second.state == "written", second.render()
    assert tree_bytes(world.memory) == before
    assert second.written == ()
    assert {record.id for record in first.records} == {record.id for record in second.records}
    assert {one.action for one in (*second.records, *second.entries)} == {"unchanged"}


def test_evidence_that_names_no_resolvable_test_is_reported_and_kept(tmp_path: Path) -> None:
    world = build_world(tmp_path)
    evidence = f"ran {TEST_FILE}::test_plain and tests/test_gone.py::test_missing"
    report = _write(
        world,
        [
            entry(
                "A-2",
                target=[target("land_pair")],
                evidence=evidence,
                scope=SCOPE,
                admission=ADMISSION,
            )
        ],
    )
    assert report.state == "written", report.render()
    (outcome,) = report.evidence
    states = {test.test: test.state for test in outcome.tests}
    assert states == {
        f"{TEST_FILE}::test_plain": "needs_facet",
        "tests/test_gone.py::test_missing": "unresolvable",
    }
    invariant = read_json(world.memory, _new_invariant_path(world))
    assert invariant["origin"]["handoff"]["evidence"] == [evidence]
    assert outcome.stored_in == (invariant["id"],)
    assert not (world.memory / f"onboarding/{TEST_FILE}.json").exists()


def test_a_validator_refusal_writes_nothing_and_names_every_violation(tmp_path: Path) -> None:
    """A hand-edited ID that collides with a stored one is never written anyway."""

    world = build_world(tmp_path)
    clash = read_json(world.memory, f"knowledge/families/{BASE_FAMILY}-landing.json")
    copy = f"knowledge/families/{BASE_FAMILY}-copy.json"
    write(world.memory, {copy: json.dumps(clash, indent=2) + "\n"})
    before = tree_bytes(world.memory)
    report = _write(world, _conforming())
    assert report.state == "refused"
    rules = {violation.rule for violation in report.violations if not violation.report_only}
    assert rules == {"R22.2-identity"}, report.render()
    printed = report.to_document()
    assert all(printed[key] == [] for key in ("records", "entries", "historyRows", "carried"))
    assert "nothing was written" in report.render()
    assert " created " not in report.render()
    assert tree_bytes(world.memory) == before


def test_problems_refuse_the_whole_operation_and_each_is_named(tmp_path: Path) -> None:
    world = build_world(tmp_path)
    before = tree_bytes(world.memory)
    unexplained = {**target("land_pair"), "rationale": ""}
    document = {
        "entries": [
            entry("A-1", target=[target("check")], scope=SCOPE, admission=ADMISSION),
            entry("A-2", target=[target("absent_function")], scope=SCOPE, admission=ADMISSION),
            entry("A-3", target=[unexplained], scope=SCOPE, admission=ADMISSION),
        ],
        "history": [
            {"subject": "INV-ZZZZZZ", "disposition": "no_impact", "reason": "r"},
            {"subject": BASE_INVARIANT, "disposition": "moved", "reason": "r", "cover": []},
            {"subject": BASE_INVARIANT, "disposition": "moved", "reason": "r", "because": "D1"},
        ],
    }
    report = _write(world, document)
    assert report.state == "refused"
    rendered = report.render()
    assert "bound more than once" in rendered
    assert "does not define 'absent_function'" in rendered
    assert "realization_rationale_absent" in rendered
    assert "unknown subject" in rendered
    assert "unknown row key(s) ['cover']" in rendered
    assert "'because' is a list" in rendered
    assert tree_bytes(world.memory) == before


def test_a_meaning_change_increments_the_revision_once_against_the_base(tmp_path: Path) -> None:
    world = build_world(tmp_path)
    changed = entry(
        "A-9",
        invariant_id=BASE_INVARIANT,
        statement="Code and memory land together.",
        evidence="review note R-7",
    )
    row = {
        "subject": BASE_INVARIANT,
        "disposition": "changed",
        "reason": "The statement was sharpened.",
        "effect": "clarify",
    }
    invariant_path = f"knowledge/invariants/{BASE_INVARIANT}-landing-pair.json"
    for _ in range(2):
        report = _write(world, {"entries": [changed], "history": [row]})
        assert report.state == "written", report.render()
        invariant = read_json(world.memory, invariant_path)
        assert invariant["revision"] == 2
        # Another leaf's origin is kept exactly; the updater's evidence goes into its own row.
        assert invariant["origin"] == {
            "task": "260101-OLD",
            "leaf": "260101-OLD-L1",
            "legacyId": "legacy-invariant-landing-pair",
        }
        (written,) = read_json(world.memory, f"knowledge/history/{LEAF_ID}.json")["rows"]
        assert written["revision"] == 2
        assert written["reason"] == ("The statement was sharpened. Evidence (A-9): review note R-7")
        assert report.evidence[0].stored_in == (
            f"knowledge/history/{LEAF_ID}.json#{BASE_INVARIANT}",
        )
    unrowed = _write(world, {"entries": [changed]})
    assert unrowed.state == "refused"
    assert f"add a row with subject {BASE_INVARIANT} to 'history'" in unrowed.render()
    stale = _write(world, {"history": [{**row, "disposition": "no_impact", "effect": None}]})
    assert stale.state == "refused"
    assert "keeps the K_B revision 1" in stale.render()


def test_incidental_is_written_as_support_and_a_closed_history_is_frozen(tmp_path: Path) -> None:
    world = build_world(tmp_path)
    incidental = target("land_pair", role="incidental")
    document = [entry("A-4", target=[incidental], scope=SCOPE, admission=ADMISSION)]
    assert _write(world, document).state == "written"
    (realization,) = [
        one
        for one in read_json(world.memory, f"onboarding/{CODE_FILE}.json")["realizes"]
        if one["id"] != BASE_REALIZATION
    ]
    assert realization["role"] == "support"
    history = f"knowledge/history/{LEAF_ID}.json"
    kept = {
        "id": "ROW-AAAAAA",
        "subject": BASE_INVARIANT,
        "disposition": "no_impact",
        "reason": "r",
        "items": [],
        "covers": [],
        "revision": 1,
    }
    closed = {"schema": "ar-history/v1", "leaf": LEAF_ID, "closed": True, "rows": [kept]}
    write(world.memory, {history: json.dumps(closed, indent=2, sort_keys=True) + "\n"})
    closed_bytes = (world.memory / history).read_bytes()
    open_closed = _write(
        world, {"history": [{"subject": BASE_INVARIANT, "disposition": "no_impact", "reason": "r"}]}
    )
    assert open_closed.state == "refused"  # closed in the candidate only: still the leaf's file
    assert "frozen" in open_closed.render()
    commit_all(world.memory, "closed")
    # L37 ruling (2026-10-01T01:57:55): the leaf closed out and was reopened on a line holding its
    # frozen file, so its rows go to the next, attempt-qualified file; the closed file is untouched.
    reopened = _write(
        world, {"history": [{"subject": BASE_INVARIANT, "disposition": "no_impact", "reason": "r"}]}
    )
    assert reopened.state == "written", reopened.render()
    assert (world.memory / history).read_bytes() == closed_bytes
    attempt = read_json(world.memory, f"knowledge/history/{LEAF_ID}-attempt-2.json")
    assert (attempt["leaf"], attempt["attempt"], attempt["closed"]) == (LEAF_ID, 2, False)
    assert [row["subject"] for row in attempt["rows"]] == [BASE_INVARIANT]
    sharpened = entry("A-9", invariant_id=BASE_INVARIANT, statement="Pairs land together.")
    contradicted = _write(world, [sharpened]).render()
    assert "ROW-AAAAAA" not in contradicted  # a frozen row is history, never a refusal
    assert "-attempt-2.json" in contradicted and "name this row again" in contradicted


def test_a_planning_run_writes_nothing_and_unconverted_memory_is_not_this_route(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = build_world(tmp_path)
    before = tree_bytes(world.memory)
    planned = _write(world, _conforming(), commit=False)
    assert planned.state == "planned" and planned.written, planned.render()
    assert tree_bytes(world.memory) == before
    # L37 carry: IDs are minted at random per run, so a plan says the ones it shows are provisional.
    assert planned.to_document()["provisionalIds"] is True
    assert "the IDs (and the file names holding them)" in planned.render()
    committed = _write(world, _conforming())
    assert committed.state == "written" and committed.to_document()["provisionalIds"] is False
    assert "provisional" not in committed.render()
    assert {one.id for one in planned.records} != {one.id for one in committed.records}
    before = tree_bytes(world.memory)
    listed = world.task_root / "handoff.json"
    listed.write_text(json.dumps(_conforming()), encoding="utf-8")
    # The database candidate's arguments are retired with the database (MIK-R26): not accepted.
    with pytest.raises(SystemExit) as exited:
        _ingest(world, listed, "--baseline", str(listed))
    assert exited.value.code == 2 and "--baseline" in capsys.readouterr().err
    (world.memory / "knowledge/layout.json").unlink()
    # An unconverted worktree has no writer: the command refuses by name and writes nothing.
    before = tree_bytes(world.memory)
    assert _ingest(world, listed, "--commit") == 2
    printed = capsys.readouterr().out
    assert "knowledge-ingest refuses the unconverted memory tree" in printed
    assert "worktree_sync" in printed and tree_bytes(world.memory) == before
    refused = _write(world, _conforming())
    assert refused.state == "refused"
    assert "unconverted" in refused.render()


def test_a_bootstrap_of_converted_memory_writes_as_a_wave(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = build_world(tmp_path)
    listed = world.root / "handoff.json"
    joined = {
        "subject": BASE_FAMILY,
        "disposition": "assigned",
        "reason": "Joined.",
        "examined": ["handoff:B-1"],
    }
    document = {
        "entries": [entry("B-1", target=[target("land_pair")], scope=SCOPE, admission=ADMISSION)],
        "history": [joined],
    }
    listed.write_text(json.dumps(document), encoding="utf-8")
    args = argparse.Namespace(hand_off_list=str(listed), commit=True, as_json=True, wave="")
    task = "knowledge-bootstrap:agents-remember"
    assert run_wave_write(args, memory_root=world.memory, code_root=world.code, task=task) == 2
    args.wave = "bootstrap-1"
    assert run_wave_write(args, memory_root=world.memory, code_root=world.code, task=task) == 0
    printed = json.loads(capsys.readouterr().out.split("\n", 1)[1])
    assert printed["state"] == "written"
    invariant = read_json(world.memory, _new_invariant_path(world))
    assert invariant["origin"]["task"] == task
    assert invariant["origin"]["wave"] == "bootstrap-1"
    history = read_json(world.memory, "knowledge/history/bootstrap-1.json")
    assert history["wave"] == "bootstrap-1"
    assert history["rows"][0]["examined"] == [{"id": invariant["id"], "revision": 1}]


def test_a_row_the_candidate_contradicts_refuses_until_it_is_named_again(tmp_path: Path) -> None:
    """Every row of the leaf's history file must agree with the candidate, not only this run's."""

    world = build_world(tmp_path)
    authored = entry("A-1", target=[target("land_pair")], scope=SCOPE, admission=ADMISSION)
    row = {
        "subject": "handoff:A-1",
        "disposition": "extended",
        "reason": "The pair gained its function.",
        "covers": [{"handoff": "A-1"}],
    }
    first = _write(world, [{**authored, "target": []}])
    assert first.state == "written", first.render()
    worklist = {
        "items": [
            {
                "kind": "touched_invariant",
                "subject": first.records[0].id,
                "id": "sha256:" + "a" * 64,
                "facts": {"record": {"baseRevision": 1}},
            }
        ]
    }
    assert (
        _write(world, {"entries": [authored], "history": [row]}, worklist=worklist).state
        == "written"
    )
    write(world.code, {CODE_FILE: "# two lines\n\n" + CODE})
    before = tree_bytes(world.memory)
    stale = _write(world, {"entries": [authored]})
    assert stale.state == "refused"
    assert "no longer carry the row's 'after' anchor" in stale.render()
    assert tree_bytes(world.memory) == before
    assert (
        _write(world, {"entries": [authored], "history": [row]}, worklist=worklist).state
        == "written"
    )
    family = {
        "subject": BASE_FAMILY,
        "disposition": "no_impact",
        "reason": "Members examined.",
        "examined": [BASE_INVARIANT],
    }
    assert _write(world, {"history": [row, family]}, worklist=worklist).state == "written"
    sharpened = entry("A-9", invariant_id=BASE_INVARIANT, statement="Pairs land together.")
    changed = {
        "subject": BASE_INVARIANT,
        "disposition": "changed",
        "reason": "r",
        "effect": "clarify",
    }
    refused = _write(world, {"entries": [sharpened], "history": [changed]})
    assert refused.state == "refused"
    assert f"examined members ['{BASE_INVARIANT}'] changed revision" in refused.render()
    fixed = _write(world, {"entries": [sharpened], "history": [changed, family]})
    assert fixed.state == "written", fixed.render()


def test_an_entry_that_names_no_record_is_refused_and_nothing_of_it_dropped(tmp_path: Path) -> None:
    world = build_world(tmp_path)
    ruling = entry(
        "R-1",
        kind="decision",
        evidence=f"ran {TEST_ID}",
        proofs=[{"test": TEST_ID, "facet": "a pair lands"}],
    )
    refused = _write(world, [ruling])
    assert refused.state == "refused"
    rendered = refused.render()
    assert "entry R-1: the entry names no record" in rendered
    assert "keep it task-local" in rendered
    assert "'proofs' prove an invariant" in rendered
    attached = {
        **_decision(links=[{"relation": "constrains", "target": BASE_INVARIANT}]),
        "entry": "R-1",
    }
    written = _write(world, {"entries": [{**ruling, "proofs": []}], "records": [attached]})
    assert written.state == "written", written.render()
    assert written.rulings == ("R-1",)
    decision = read_json(world.memory, _record_path(world, "decisions"))
    assert decision["origin"]["handoff"]["evidence"] == [f"ran {TEST_ID}"]


def test_a_rerun_that_changes_a_locator_removes_this_leafs_old_entry(tmp_path: Path) -> None:
    """Line-range and whole-file anchors; the replaced entry goes, other leaves' entries stay."""

    world = build_world(tmp_path)
    first = entry("A-5", target=[target("land_pair")], scope=SCOPE, admission=ADMISSION)
    assert _write(world, [first]).state == "written"
    ranged = {"path": CODE_FILE, "locator": {"kind": "line_range", "start": 4, "end": 6}}
    whole = {"path": TEST_FILE, "locator": {"kind": "file"}}
    second = {**first, "target": [{**ranged, "rationale": "r"}, {**whole, "rationale": "w"}]}
    report = _write(world, [second])
    assert report.state == "written", report.render()
    assert [one.action for one in report.entries] == ["created", "created", "removed"]
    realizes = read_json(world.memory, f"onboarding/{CODE_FILE}.json")["realizes"]
    assert {one["id"] for one in realizes} >= {BASE_REALIZATION}
    (mine,) = [one for one in realizes if one["id"] != BASE_REALIZATION]
    body = "".join(CODE.splitlines(keepends=True)[3:6]).encode()
    assert mine["anchor"]["locator"] == {"kind": "line_range", "start": 4, "end": 6}
    assert mine["anchor"]["content"] == f"sha256:{hashlib.sha256(body).hexdigest()}"
    (file_entry,) = read_json(world.memory, f"onboarding/{TEST_FILE}.json")["realizes"]
    whole_bytes = (world.code / TEST_FILE).read_bytes()
    assert file_entry["anchor"]["content"] == f"sha256:{hashlib.sha256(whole_bytes).hexdigest()}"


def test_the_bootstrap_command_dispatches_converted_memory_to_the_file_writer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    world = build_world(tmp_path)
    listed = world.root / "handoff.json"
    authored = entry("B-2", target=[target("land_pair")], scope=SCOPE, admission=ADMISSION)
    _requirement_packet(world)
    listed.write_text(
        json.dumps({"entries": [authored], "records": [_lifted_d12()]}), encoding="utf-8"
    )
    admission = SimpleNamespace(
        memory_worktree=world.memory, code_worktree=world.code, scope="knowledge-bootstrap:repo"
    )
    authority = SimpleNamespace(coordination_root=world.root)
    admitted = SimpleNamespace(admission=admission, authority=authority)
    monkeypatch.setattr(knowledge_bootstrap, "_admitted", lambda _args: admitted)
    argv = ["knowledge-bootstrap", "--repo", "repo", "--list", str(listed), "--json"]
    assert main([*argv, "--authorization-ref", "boot", "--wave", "wave-1", "--commit"]) == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused["state"] == "refused" and not refused["records"]
    assert [one["state"] for one in refused["requirementEndpoints"]] == ["resolved", "unresolved"]
    _repair_lifted_endpoint(world, listed)
    assert main([*argv, "--authorization-ref", "boot", "--wave", "wave-1", "--commit"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["state"] == "written" and printed["authorization"] == "boot"
    assert read_json(world.memory, _new_invariant_path(world))["origin"]["wave"] == "wave-1"
    # The wave resolves requirement endpoints through the admitted coordination root (review F4).
    endpoints = [(one["field"], one["state"]) for one in printed["requirementEndpoints"]]
    assert endpoints == [("links.2", "resolved"), ("links.3", "resolved")]


def test_the_leaf_file_route_refuses_a_blank_authorization_and_reports_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = build_world(tmp_path)
    listed = world.task_root / "handoff.json"
    listed.write_text(json.dumps(_conforming()), encoding="utf-8")
    write(world.contract.parent, {"knowledge-worklist.json": json.dumps({"items": []})})
    argv = ["knowledge-ingest", "--contract", str(world.contract), "--list", str(listed)]
    assert main([*argv, "--authorization-ref", "  "]) == 2
    assert "--authorization-ref must not be blank" in capsys.readouterr().out
    wraps = mock.patch.object(write_body, "write_knowledge", wraps=write_knowledge)
    with wraps as wrote:
        assert main([*argv, "--authorization-ref", "curator-7", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["authorization"] == "curator-7"
    # Review R1, F10: a trailerless HEAD converts at the leaf's code base B, as the gate does.
    assert wrote.call_args.args[0].code_base == load_contract(world.contract).code_base_commit


def test_family_route_rules_are_reports_in_the_writer_and_refusals_at_a_commit_route(
    tmp_path: Path,
) -> None:
    """MIK-R04 rule 6: a mid-leaf coverage break is written; the commit route still refuses it."""

    world = build_world(tmp_path)
    outside = {
        "path": TEST_FILE,
        "locator": {"kind": "symbol", "value": "test_plain"},
        "rationale": "It exercises the pair outside the family's route.",
    }
    joined = {
        "key": "F-join",
        "kind": "family",
        "id": BASE_FAMILY,
        "fields": {"members": [BASE_INVARIANT, "handoff:A-6"]},
    }
    examined = {
        "subject": BASE_FAMILY,
        "disposition": "assigned",
        "reason": "A new member joined; its route follows in a later run.",
        "examined": [BASE_INVARIANT, "handoff:A-6"],
    }
    document = {
        "entries": [entry("A-6", target=[outside], scope=SCOPE, admission=ADMISSION)],
        "records": [joined],
        "history": [examined],
    }
    report = _write(world, document)
    assert report.state == "written", report.render()
    coverage = [one for one in report.violations if one.rule == "R04.2-coverage"]
    assert coverage and all(one.report_only for one in coverage), report.render()
    base = knowledge_tree_from_git(world.memory, "HEAD")
    with pytest.raises(KnowledgeValidationError, match=r"R04\.2-coverage"):
        require_valid_commit(
            knowledge_tree_from_directory(world.memory),
            bases=(base,),
            code=CodeDirectory("code", world.code),
        )


def test_the_writer_refuses_a_new_invariant_whose_claim_the_tree_does_not_support(
    tmp_path: Path,
) -> None:
    """MIK-R27: the validator's admission rule refuses inside the writer, and nothing is written."""

    world = build_world(tmp_path)
    before = tree_bytes(world.memory)
    claim = {"criteria": ["guarded_by_test"], "justification": "test_plain proves the landing."}
    authored = entry("G-1", target=[target("land_pair")], scope=SCOPE, admission=claim)

    refused = _write(world, [authored])
    assert refused.state == "refused"
    assert "[R27.2-new-record]" in refused.render() and "guarded_by_test" in refused.render()
    assert tree_bytes(world.memory) == before

    proven = {**authored, "proofs": [{"test": f"{TEST_FILE}::test_plain", "facet": "it lands"}]}
    assert _write(world, [proven]).state == "written"


def test_a_moved_row_whose_after_names_another_path_relocates_the_entry(tmp_path: Path) -> None:
    """L06 ruling Q6 (MIK-R07 rule 4, MIK-R12 rule 2): a moved row re-anchors an entry across files.

    The file moves; the curator's ``moved`` row names the entry and its new ``path``. The writer
    moves the entry into that file's sidecar with its ID and authored fields, and fills ``blob``
    and ``content`` at C. An extended row must still cover an added entry.
    """

    world = build_world(tmp_path)
    moved = "pkg/moved/landing.py"
    (world.code / "pkg/moved").mkdir(parents=True)
    git(world.code, "mv", CODE_FILE, moved)
    # MIK-R53 rule 10: the moved entry's new sidecar needs its card in the same run -- a new
    # sidecar without Markdown is new debt and refuses at once.
    (world.memory / "onboarding/pkg/moved").mkdir(parents=True)
    (world.memory / "onboarding/pkg/moved/landing.py.md").write_text("# landing\n")
    cover = {"id": BASE_REALIZATION, "path": moved}
    refused = _write(
        world,
        {
            "history": [
                {
                    "subject": BASE_INVARIANT,
                    "disposition": "extended",
                    "reason": "r",
                    "covers": [cover],
                }
            ]
        },
    )
    assert refused.state == "refused"
    assert any(
        "an extended invariant row covers an added entry" in one.message for one in refused.problems
    )
    # Review F1 and N7: a path that is empty, absolute or escapes the repository, or a path on a
    # cover that also removes its entry, is a named problem -- never an uncaught error.
    untouched = tree_bytes(world.memory)
    for bad, named in (
        ({"id": BASE_REALIZATION, "path": "../outside.py"}, "not a repository path"),
        ({"id": BASE_REALIZATION, "path": "/abs/landing.py"}, "not a repository path"),
        ({"id": BASE_REALIZATION, "path": ""}, "not a repository path"),
        ({"id": BASE_REALIZATION, "path": moved, "remove": True}, "either removes"),
    ):
        row = {"subject": BASE_INVARIANT, "disposition": "moved", "reason": "r", "covers": [bad]}
        report = _write(world, {"history": [row]})
        assert report.state == "refused", bad
        assert any(named in one.message for one in report.problems), report.render()
    assert tree_bytes(world.memory) == untouched

    document = {
        "history": [
            {
                "subject": BASE_INVARIANT,
                "disposition": "moved",
                "reason": "The module moved into pkg/moved.",
                "covers": [cover],
            }
        ]
    }
    report = _write(world, document)
    assert report.state == "written", report.render()
    old_sidecar = read_json(world.memory, f"onboarding/{CODE_FILE}.json")
    assert BASE_REALIZATION not in {one["id"] for one in old_sidecar["realizes"]}
    new_sidecar = read_json(world.memory, f"onboarding/{moved}.json")
    (relocated,) = new_sidecar["realizes"]
    assert relocated["id"] == BASE_REALIZATION and relocated["role"] == "primary-authority"
    blob = git(world.code, "hash-object", moved)
    assert relocated["anchor"]["blob"] == blob
    history = read_json(world.memory, f"knowledge/history/{LEAF_ID}.json")
    (row,) = history["rows"]
    (covered,) = row["covers"]
    assert covered["before"]["path"] == CODE_FILE and covered["after"]["path"] == moved
    assert covered["after"]["content"] == covered["before"]["content"]  # same symbol body
    assert InvariantRow.model_validate(row).disposition == "moved"
    # A rerun of the same list finds the entry already there and changes nothing.
    before = tree_bytes(world.memory)
    assert _write(world, document).state == "written"
    assert tree_bytes(world.memory) == before


def test_a_cover_revises_a_realization_entrys_rationale_in_place(tmp_path: Path) -> None:
    """L37 P1c, C5: a rationale that no longer describes the code is corrected under the
    invariant's row. The entry keeps its ID, role, invariant and anchor. A blank rationale, one
    beside ``remove`` and one on a proof entry are named problems, and nothing is written."""

    world = build_world(tmp_path)
    assert _write(world, _conforming()).state == "written"
    (proof,) = read_json(world.memory, f"onboarding/{TEST_FILE}.json")["proves"]
    (entry,) = (
        one
        for one in read_json(world.memory, f"onboarding/{CODE_FILE}.json")["realizes"]
        if one["id"] == BASE_REALIZATION
    )
    untouched = tree_bytes(world.memory)

    def covering(subject: str, cover: dict[str, Any]) -> dict[str, Any]:
        reason = "The rationale described the old code."
        row = {"subject": subject, "disposition": "no_impact", "reason": reason, "covers": [cover]}
        return {"history": [row]}

    for subject, bad, named in (
        (BASE_INVARIANT, {"id": BASE_REALIZATION, "rationale": " "}, "non-empty text"),
        (
            BASE_INVARIANT,
            {"id": BASE_REALIZATION, "rationale": "Gone.", "remove": True},
            "either removes its entry or revises its rationale",
        ),
        (proof["invariant"], {"id": proof["id"], "rationale": "It lands."}, "a proof has a facet"),
    ):
        refused = _write(world, covering(subject, bad))
        assert refused.state == "refused", bad
        assert any(named in one.message for one in refused.problems), refused.render()
    assert tree_bytes(world.memory) == untouched

    revised = "Returns the pair as one value, so a caller cannot land one half."
    document = covering(BASE_INVARIANT, {"id": BASE_REALIZATION, "rationale": revised})
    report = _write(world, document)
    assert report.state == "written", report.render()
    (after,) = (
        one
        for one in read_json(world.memory, f"onboarding/{CODE_FILE}.json")["realizes"]
        if one["id"] == BASE_REALIZATION
    )
    assert after == {**entry, "rationale": revised} and entry["rationale"] != revised
    (row,) = read_json(world.memory, f"knowledge/history/{LEAF_ID}.json")["rows"]
    assert [cover["id"] for cover in row["covers"]] == [BASE_REALIZATION]
    before = tree_bytes(world.memory)
    assert _write(world, document).state == "written"  # a rerun changes nothing
    assert tree_bytes(world.memory) == before


R04 = {
    "task": {"repository": "agents-remember", "path": "260928_family"},
    "packet": "requirements/MIK-R04-v2-family-routes.md",
    "id": "MIK-R04",
    "version": "v2",
}


def _requirement_packet(world: World) -> None:
    """MIK-R04@v2 in the coordination root the contract names, for the owner to resolve."""

    packet = world.root / "tasks/agents-remember/260928_family" / R04["packet"]
    table = "| Field | Value |\n| --- | --- |\n| Stable ID | MIK-R04 |\n| Version | v2 |\n"
    write(packet.parent, {packet.name: f"# R04\n\n{table}"})


def _repair_lifted_endpoint(world: World, listed: Path) -> None:
    document = json.loads(listed.read_text(encoding="utf-8"))
    reference = document["records"][0]["fields"]["links"][3]["target"]
    reference["packet"] = "requirements/MIK-R04-v9-family-routes.md"
    packet = world.root / "tasks/agents-remember/260928_family" / reference["packet"]
    write(
        packet.parent,
        {
            packet.name: "# R04\n\n| Field | Value |\n| --- | --- |\n| Stable ID | MIK-R04 |\n| Version | v9 |\n"
        },
    )
    listed.write_text(json.dumps(document), encoding="utf-8")


def _lifted_d12(**fields: Any) -> dict[str, Any]:
    """D12 lifted from its ruling: governs the base invariant, reopens on it, motivated MIK-R04."""

    document = _decision("D-12", **fields)
    del document["entry"]
    document["slug"] = "local-family-routes"
    document["fields"]["links"] = [
        {"relation": "constrains", "target": BASE_INVARIANT},
        {"relation": "reconsider_on", "target": BASE_INVARIANT, "alternative": 1},
        {"relation": "motivated_change_to", "target": R04},
        {"relation": "motivated_change_to", "target": {**R04, "version": "v9"}},
    ]
    return document


def test_a_lifted_decision_round_trips_and_its_requirement_endpoints_are_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """MIK-R13: a decision with a rejected alternative is written; endpoints resolve or are reported."""

    world = build_world(tmp_path)
    _requirement_packet(world)
    listed = world.task_root / "notes" / "decisions.json"
    write(listed.parent, {listed.name: json.dumps({"records": [_lifted_d12()]})})
    before = tree_bytes(world.memory)
    assert _ingest(world, listed, "--commit") == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["state"] == "refused" and not printed["records"], printed
    assert tree_bytes(world.memory) == before
    endpoints = [
        (one["field"], one["state"], one["code"]) for one in printed["requirementEndpoints"]
    ]
    assert endpoints == [
        ("links.2", "resolved", ""),
        ("links.3", "unresolved", "task-intent-requirement-packet-version-mismatch"),
    ]
    assert not [one for one in printed["violations"] if one["rule"].startswith("R13")]
    _repair_lifted_endpoint(world, listed)
    assert _ingest(world, listed, "--commit") == 0
    printed = json.loads(capsys.readouterr().out)
    (record,) = printed["records"]
    stored = parse_document_text((world.memory / record["path"]).read_text())
    assert stored.to_document()["alternatives"][1]["reconsider_when"] == "Never."
    before = tree_bytes(world.memory)
    assert _ingest(world, listed, "--commit") == 0
    assert json.loads(capsys.readouterr().out)["records"][0]["action"] == "unchanged"
    assert tree_bytes(world.memory) == before


def test_a_decision_that_breaks_a_content_rule_is_refused_and_nothing_is_written(
    tmp_path: Path,
) -> None:
    world = build_world(tmp_path)
    before = tree_bytes(world.memory)
    alternatives = [
        {"option": "Land together", "status": "chosen", "reason": "One pair."},
        {"option": "Land apart", "status": "deferred", "reason": "Drift."},
    ]
    report = _write(world, {"records": [_lifted_d12(alternatives=alternatives)]})
    assert report.state == "refused"
    refusals = {(one.rule, one.field) for one in report.violations if not one.report_only}
    assert refusals == {("R13.1-reconsider-when", "alternatives.1.reconsider_when")}
    assert report.requirements[0].state == "unresolved"  # no coordination root: reported only
    assert tree_bytes(world.memory) == before


# --------------------------------------------------------------------------------------------------
# The cutover (L37): knowledge-bootstrap under the cutover lock, and the crossing owner's rows
# --------------------------------------------------------------------------------------------------


def _bootstrap(world: World, memory: Path) -> str:
    """One ``knowledge-bootstrap`` run on the unconverted ``memory``: the refusal it prints."""

    admitted = SimpleNamespace(
        admission=SimpleNamespace(memory_worktree=memory, code_worktree=world.code, scope="t"),
        authority=SimpleNamespace(coordination_root=world.root),
    )
    args = argparse.Namespace(hand_off_list="list.json", authorization_ref="a", commit=True)
    with mock.patch("builtins.print") as printed:
        assert knowledge_bootstrap._run(args, cast(Any, admitted)) == 2
    return str(printed.call_args.args[0])


def test_knowledge_bootstrap_refuses_unconverted_memory_with_or_without_converted_memory_elsewhere(
    tmp_path: Path,
) -> None:
    """MIK-R46 rules 1 and 2: an unconverted root is refused, naming how it converts.

    In a repository that holds converted memory the refusal names the converted line; in one
    that holds none it says so. Both carry the conversion command and the crossing sync.
    """

    world = build_world(tmp_path)  # its main branch holds the layout marker
    plain = tmp_path / "plain"
    git(world.memory, "worktree", "add", "-q", "-b", "plain", str(plain))
    git(plain, "rm", "-q", "knowledge/layout.json")
    commit_all(plain, "an unconverted line")
    refused = _bootstrap(world, plain)
    assert "knowledge-bootstrap refuses" in refused and "crossing sync" in refused

    other = tmp_path / "other"  # a repository that holds no converted memory
    other.mkdir()
    git(other, "init", "-q", "-b", "main")
    git(other, "config", "user.email", "fixture@example.invalid")
    git(other, "config", "user.name", "writer fixture")
    write(other, {"onboarding/a.py.md": "# a\n"})
    commit_all(other, "unconverted")
    before = tree_bytes(other)
    legacy = _bootstrap(world, other)
    assert "knowledge-bootstrap refuses the unconverted memory of" in legacy
    assert "legacy format" in legacy
    assert "agents-remember knowledge-convert" in legacy and "worktree_sync" in legacy
    assert "holds no converted memory yet" in legacy
    assert tree_bytes(other) == before and not list(other.rglob("*.sqlite"))


def test_a_master_line_crossing_records_its_rows_through_the_writer(tmp_path: Path) -> None:
    """L24 carry (at L37): the curator's rows for a ``crossing`` owner, into
    ``<task-id>-crossing-<n>.json``, through ``knowledge-ingest --crossing``; rows only."""

    world = build_world(tmp_path)
    parked = build_crossing_world(world)
    parked.store.write(parked.record)
    series, crossing = parked.contract, parked.owner
    history = parked.memory / f"knowledge/history/{crossing}.json"
    row = {"subject": BASE_INVARIANT, "disposition": "no_impact", "reason": "Both sides agree."}
    listed = tmp_path / "rows.json"
    listed.write_text(json.dumps({"history": [row]}), encoding="utf-8")

    def run(contract: Any, name: str, **fields: Any) -> int:
        args = argparse.Namespace(
            hand_off_list=str(listed),
            authorization_ref="crossing-review",
            commit=True,
            as_json=False,
            crossing=name,
        )
        for key, value in fields.items():
            setattr(args, key, value)
        return knowledge_write_route.run_crossing_write(args, contract)

    refused, written = knowledge_write_route.EXIT_REFUSED, knowledge_write_route.EXIT_WRITTEN
    leaf = load_contract(world.contract)
    with mock.patch("builtins.print") as printed:
        assert run(leaf, f"{leaf.task_id}-crossing-1") == refused  # a leaf contract, its own id
    assert "names the master's series contract" in str(printed.call_args.args[0])
    assert run(series, f"{series.task_id}-crossing-2") == refused  # a different crossing
    assert run(series, crossing, authorization_ref=" ") == refused  # a blank authorization
    assert run("no such contract", crossing) == refused  # an unreadable contract
    wraps = mock.patch.object(write_body, "write_knowledge", wraps=write_knowledge)
    with wraps as wrote:
        assert run(series, crossing) == written
    assert wrote.call_args.args[0].code_base == parked.record.code.resultHead
    recorded = json.loads(history.read_text())
    assert (recorded["crossing"], recorded["closed"]) == (crossing, False)
    assert [one["subject"] for one in recorded["rows"]] == [BASE_INVARIANT]
    assert all(one["id"].startswith("ROW-") and one["revision"] for one in recorded["rows"])

    entries = write_knowledge(
        WriteRequest(
            memory_root=parked.memory,
            code_root=world.code,
            owner=Owner(task=TASK_ID, kind="crossing", id=crossing),
            handoff_path="rows.json",
            document={"entries": [entry("X-1")], "history": [row]},
        )
    )
    assert entries.state == "refused" and "no entry, ruling or new record" in entries.render()

    write(
        parked.memory,
        {history.relative_to(parked.memory).as_posix(): json.dumps({**recorded, "closed": True})},
    )
    assert run(series, crossing) == refused  # frozen at the crossing sync's commit


def _assert_writer_contracts_and_refresh_opt_out(tmp_path: Path, subtests: pytest.Subtests) -> None:
    # 1. Refused WriteReport exposes structured ValidationProblem and empty WriteManifest
    #    without changing existing refusal text.
    bad_world = build_world(tmp_path / "bad-writer")
    refused = write_knowledge(
        WriteRequest(
            memory_root=bad_world.memory,
            code_root=bad_world.code,
            owner=Owner(task=TASK_ID, kind="leaf", id=LEAF_ID),
            handoff_path="bad.json",
            document={"entries": "not-a-list"},
        )
    )
    assert refused.state == "refused"
    assert refused.write_manifest.written == ()
    assert refused.write_manifest.removed == ()
    assert len(refused.validation_problems) == 1
    problem = refused.validation_problems[0]
    assert problem.code == "invalid-section-type"
    assert problem.where_section == "entries"
    assert problem.expected_kind == "list"
    assert problem.observed_kind == "str"
    assert "a section is a JSON list" in problem.message
    doc = refused.to_document()
    assert doc["writeManifest"] == {"written": [], "removed": [], "external_written": []}
    assert doc["validationProblems"][0]["where_section"] == "entries"

    # 1b. Structured problem attribution preserves dotted entry IDs, record IDs, and history fields.
    dotted_entry = entry("BUG-R107@v1 §2.1")
    bad_entry_field = entry("BUG-R107@v1 §2.2")
    bad_entry_field["evidence"] = 42
    bad_record = _decision("D-BAD", status="accepted")
    bad_record["id"] = "DEC-01JABC"
    bad_keep_record = {
        "key": "R-KEEP",
        "kind": "invariant",
        "id": BASE_INVARIANT,
        "keep": "title",
        "fields": {"status": "active", "title": 123},
    }
    bad_patch_record = {
        "key": "R-PATCH",
        "kind": "dependent",
        "id": "DPD-01JABC",
        "fields": {"stands_on_patch": {"keep_unchanged": "yes", "add": "not-a-list"}},
    }
    multi_refused = write_knowledge(
        WriteRequest(
            memory_root=bad_world.memory,
            code_root=bad_world.code,
            owner=Owner(task=TASK_ID, kind="leaf", id=LEAF_ID),
            handoff_path="bad-structured.json",
            document={
                "entries": [dotted_entry, bad_entry_field],
                "records": [_decision("D-OK"), bad_record, bad_keep_record, bad_patch_record],
                "history": [
                    {
                        "subject": BASE_INVARIANT,
                        "disposition": "stands",
                        "reason": "Bad items & tests.",
                        "items": 42,
                        "testsRun": "bad",
                    },
                    {
                        "subject": BASE_INVARIANT,
                        "disposition": "stands",
                        "reason": "Bad because field.",
                        "because": "DEC-01JABC",
                        "items": [123],
                    },
                ],
            },
        )
    )
    assert multi_refused.state == "refused"
    entry_probs = [p for p in multi_refused.validation_problems if p.where_section == "entries"]
    assert any(p.target_id == "BUG-R107@v1 §2.1" and p.where_field is None for p in entry_probs), (
        entry_probs
    )
    assert any(
        p.target_id == "BUG-R107@v1 §2.2"
        and p.where_index == 2
        and p.where_field == "evidence"
        and p.expected_kind == "str|list[str]"
        and p.observed_kind == "int"
        for p in entry_probs
    ), entry_probs
    assert not any(p.where_field in {"1", "2"} for p in entry_probs), entry_probs
    rec_probs = [p for p in multi_refused.validation_problems if p.where_section == "records"]
    assert any(
        p.target_id == "DEC-01JABC" and p.where_index == 2 and p.where_field == "fields.status"
        for p in rec_probs
    ), rec_probs
    assert any(
        p.where_index == 3
        and p.where_field == "keep"
        and p.expected_kind == "list[str]"
        and p.observed_kind == "str"
        for p in rec_probs
    ), rec_probs
    assert any(
        p.where_index == 3
        and p.where_field == "fields.title"
        and p.expected_kind == "str"
        and p.observed_kind == "int"
        for p in rec_probs
    ), rec_probs
    assert any(
        p.where_index == 4
        and p.where_field == "fields.stands_on_patch.keep_unchanged"
        and p.expected_kind == "bool"
        and p.observed_kind == "str"
        for p in rec_probs
    ), rec_probs
    assert any(
        p.where_index == 4
        and p.where_field == "fields.stands_on_patch.add"
        and p.expected_kind == "list"
        and p.observed_kind == "str"
        for p in rec_probs
    ), rec_probs
    hist_probs = [p for p in multi_refused.validation_problems if p.where_section == "history"]
    assert any(
        p.where_index == 1
        and p.where_field == "items"
        and p.expected_kind == "list[str]"
        and p.observed_kind == "int"
        for p in hist_probs
    ), hist_probs
    assert any(
        p.where_index == 1
        and p.where_field == "testsRun"
        and p.expected_kind == "list"
        and p.observed_kind == "str"
        for p in hist_probs
    ), hist_probs
    assert any(
        p.where_index == 2
        and p.where_field == "because"
        and p.expected_kind == "list"
        and p.observed_kind == "str"
        for p in hist_probs
    ), hist_probs
    assert any(
        p.where_index == 2
        and p.where_field == "items"
        and p.expected_kind == "str"
        and p.observed_kind == "int"
        for p in hist_probs
    ), hist_probs
    _assert_history_test_validation_kinds()
    _assert_writer_brief_refresh_and_partial_failure(tmp_path)
    _assert_tracked_symlink_refusal_and_regular_control(tmp_path, subtests)


def _assert_tracked_symlink_refusal_and_regular_control(
    tmp_path: Path, subtests: pytest.Subtests
) -> None:
    from agents_remember.application.knowledge_writer.code_anchors import (  # noqa: PLC0415
        CodeSnapshot,
    )

    with subtests.test("writer_refuses_new_file_locator_on_tracked_symlink_regular_control_ok"):
        sym_world = build_world(tmp_path / "tracked-symlink")
        (sym_world.code / "pkg/link.py").symlink_to("landing.py")
        write(sym_world.code, {"pkg/regular.py": "def regular() -> int:\n    return 1\n"})
        commit_all(sym_world.code, "add tracked symlink and regular file")
        snap = CodeSnapshot.capture(sym_world.code)
        assert "pkg/link.py" in snap.symlinks and "pkg/link.py" in snap.blobs
        assert "pkg/regular.py" not in snap.symlinks

        symlink_doc = {
            "entries": [
                entry(
                    "SYM-1",
                    scope=SCOPE,
                    admission=ADMISSION,
                    target=[
                        {
                            "path": "pkg/link.py",
                            "locator": {"kind": "file"},
                            "role": "primary-authority",
                            "rationale": "Targets tracked symlink.",
                        }
                    ],
                )
            ]
        }
        refused = write_knowledge(
            WriteRequest(
                memory_root=sym_world.memory,
                code_root=sym_world.code,
                owner=OWNER,
                handoff_path="notes/symlink.json",
                document=symlink_doc,
                commit=True,
                worklist={"items": []},
            )
        )
        assert refused.state == "refused", refused.render()
        assert any(v.path == "onboarding/pkg/link.py.json" for v in refused.violations), (
            refused.violations
        )
        assert not (sym_world.memory / "onboarding/pkg/link.py.json").exists()

        regular_doc = {
            "entries": [
                entry(
                    "REG-1",
                    scope=SCOPE,
                    admission=ADMISSION,
                    target=[
                        {
                            "path": "pkg/regular.py",
                            "locator": {"kind": "file"},
                            "role": "primary-authority",
                            "rationale": "Targets tracked regular file.",
                        }
                    ],
                )
            ]
        }
        accepted = write_knowledge(
            WriteRequest(
                memory_root=sym_world.memory,
                code_root=sym_world.code,
                owner=OWNER,
                handoff_path="notes/regular.json",
                document=regular_doc,
                commit=True,
                worklist={"items": []},
            )
        )
        assert accepted.state == "written", accepted.render()
        assert (sym_world.memory / "onboarding/pkg/regular.py.json").is_file()


def _assert_history_test_validation_kinds() -> None:
    from agents_remember.application.knowledge_writer import WriteReport  # noqa: PLC0415
    from agents_remember.application.knowledge_writer.handoff import read_handoff  # noqa: PLC0415

    forbidden_codes = {
        "literal_error",
        "too_short",
        "missing",
        "value_error",
        "extra_forbidden",
        "string_too_short",
    }

    def serialized(fields: dict[str, Any]) -> list[dict[str, Any]]:
        row = {"subject": "INV-123ABC", "disposition": "stands", "reason": "Revision", **fields}
        _, probs = read_handoff({"history": [row]})
        rep = WriteReport(
            state="refused", owner="probe", memory_root="", code_tree="", problems=tuple(probs)
        )
        out: list[dict[str, Any]] = rep.to_document()["validationProblems"]
        for item in out:
            assert item.get("expected_kind") not in forbidden_codes, (fields, out)
        return out

    # Positive control: valid testsRun produces no validation problems.
    assert serialized({"testsRun": [{"test": "x", "result": "passed"}]}) == []

    # Invalid literal value & sibling too_short on testsRun.
    bad_res = serialized({"testsRun": [{"test": "x", "result": 42}]})
    assert bad_res[0]["where_field"] == "testsRun.0.result"
    assert bad_res[0]["expected_kind"] == "literal['passed','failed']"
    assert bad_res[0]["observed_kind"] == "int"
    assert "Input should be 'passed' or 'failed'" in bad_res[0]["message"]
    assert bad_res[1]["where_field"] == "testsRun"
    assert "expected_kind" not in bad_res[1]
    assert bad_res[1]["observed_kind"] == "list"

    # Empty testsRun (too_short constraint, not a type mismatch).
    empty_run = serialized({"testsRun": []})
    assert len(empty_run) == 1 and empty_run[0]["where_field"] == "testsRun"
    assert "expected_kind" not in empty_run[0] and empty_run[0]["observed_kind"] == "list"

    # Invalid literal for noProofRecorded.
    bad_np = serialized({"noProofRecorded": "yes"})
    assert len(bad_np) == 1 and bad_np[0]["where_field"] == "noProofRecorded"
    assert bad_np[0]["expected_kind"] == "literal[true]"
    assert bad_np[0]["observed_kind"] == "str"

    # Missing required field in testsRun item omits observed_kind and reports declared kind.
    miss_res = serialized({"testsRun": [{"test": "x"}]})
    assert miss_res[0]["where_field"] == "testsRun.0.result"
    assert miss_res[0]["expected_kind"] == "literal['passed','failed']"
    assert "observed_kind" not in miss_res[0]
    assert miss_res[1]["where_field"] == "testsRun" and "expected_kind" not in miss_res[1]

    # Container, item-object, testsNotRun field, extra_forbidden, and model validator checks.
    bad_item = serialized({"testsRun": [123]})
    assert bad_item[0]["where_field"] == "testsRun.0"
    assert bad_item[0]["expected_kind"] == "object" and bad_item[0]["observed_kind"] == "int"
    bad_not_run = serialized({"testsNotRun": [{"test": "x", "reason": 99}]})
    assert bad_not_run[0]["where_field"] == "testsNotRun.0.reason"
    assert bad_not_run[0]["expected_kind"] == "str" and bad_not_run[0]["observed_kind"] == "int"
    extra_err = serialized({"testsRun": [{"test": "x", "result": "passed", "extra": 1}]})
    assert extra_err[0]["where_field"] == "testsRun.0.extra"
    assert "expected_kind" not in extra_err[0] and extra_err[0]["observed_kind"] == "int"
    dup_err = serialized(
        {
            "testsRun": [{"test": "a::b", "result": "passed"}],
            "testsNotRun": [{"test": "a::b", "reason": "skipped"}],
        }
    )
    assert dup_err and "expected_kind" not in dup_err[0]


def _assert_writer_brief_refresh_and_partial_failure(tmp_path: Path) -> None:
    from agents_remember.application.knowledge_write_route import (  # noqa: PLC0415
        WriteSubmission,
    )
    from agents_remember.application.knowledge_writer import WriteReport  # noqa: PLC0415
    from agents_remember.kernel.memory_ignore import ignore_briefs  # noqa: PLC0415

    # 2. leaf_write_report(refresh_briefs=False) skips briefs while default True preserves INV-T50898
    #    and reports all created briefs in writeManifest.written.
    for refresh_briefs in (False, True):
        branch = build_world(tmp_path / f"refresh-{refresh_briefs}")
        ignore_briefs(branch.memory)
        (branch.contract.parent / "knowledge-worklist.json").write_text(
            json.dumps({"items": []}), encoding="utf-8"
        )
        contract = load_contract(branch.contract)
        report = knowledge_write_route.leaf_write_report(
            contract,
            WriteSubmission(
                document=_every_kind(branch),
                handoff_path="notes/handoff.json",
                authorization_ref="curator",
                commit=True,
            ),
            refresh_briefs=refresh_briefs,
        )
        assert isinstance(report, WriteReport), report
        assert report.state == "written", report.render()
        assert report.write_manifest.written
        briefs_dir = branch.memory / "briefs"
        assert briefs_dir.exists() is refresh_briefs
        disk_briefs = (
            {
                p.relative_to(branch.memory).as_posix()
                for p in briefs_dir.rglob("*")
                if p.is_file() and p.name != ".lock"
            }
            if briefs_dir.exists()
            else set()
        )
        manifest_briefs = {p for p in report.write_manifest.written if p.startswith("briefs/")}
        assert manifest_briefs == disk_briefs
        if refresh_briefs:
            assert disk_briefs, "expected brief files written on default refresh_briefs=True"

    # 3. Mid-batch brief write OSError reports every brief already written on disk in
    #    writeManifest.written, leaves zero stray .tmp files, and records the failure note.
    import os  # noqa: PLC0415
    from unittest.mock import patch  # noqa: PLC0415

    partial_branch = build_world(tmp_path / "refresh-partial-fail")
    ignore_briefs(partial_branch.memory)
    (partial_branch.contract.parent / "knowledge-worklist.json").write_text(
        json.dumps({"items": []}), encoding="utf-8"
    )
    partial_contract = load_contract(partial_branch.contract)
    real_replace = os.replace
    brief_replace_calls = 0

    def fail_second_brief(src: Any, dst: Any) -> None:
        nonlocal brief_replace_calls
        if "briefs" in Path(dst).parts:
            brief_replace_calls += 1
            if brief_replace_calls == 2:
                raise OSError("disk full")
        real_replace(src, dst)

    with patch("os.replace", side_effect=fail_second_brief):
        partial_report = knowledge_write_route.leaf_write_report(
            partial_contract,
            WriteSubmission(
                document=_every_kind(partial_branch),
                handoff_path="notes/handoff-partial.json",
                authorization_ref="curator",
                commit=True,
            ),
            refresh_briefs=True,
        )
    assert isinstance(partial_report, WriteReport), partial_report
    assert partial_report.state == "written"
    assert any("disk full" in n for n in partial_report.notes), partial_report.notes
    partial_disk_briefs = {
        p.relative_to(partial_branch.memory).as_posix()
        for p in (partial_branch.memory / "briefs").rglob("*")
        if p.is_file() and p.name != ".lock"
    }
    assert partial_disk_briefs, "expected first brief written before simulated 2nd-brief failure"
    assert not any(p.endswith(".tmp") for p in partial_disk_briefs), partial_disk_briefs
    partial_manifest_briefs = {
        p for p in partial_report.write_manifest.written if p.startswith("briefs/")
    }
    assert partial_manifest_briefs == partial_disk_briefs
