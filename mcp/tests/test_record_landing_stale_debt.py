"""Recording work already on its source line keeps stale-entry debt rather than refusing it.

The cases pin the three moving parts: the recognition of a stale-only refusal, the record cell that
keeps the names across a publication round-trip, and the cleanup refusal that names the route.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

import anyio
import pytest

MCP_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(MCP_SRC))

from agents_remember.application import tool_response
from agents_remember.application.tool_answer_log import tool_call_context
from agents_remember.application.worktree_tools import LandedCommits
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, load_config
from agents_remember.mcp.server import create_server
from agents_remember.mcp.tools.worktree import worktree_record_landing_payload
from agents_remember.models.tokens import count_response_tokens
from agents_remember.models.tools.tool_answer import (
    TOOL_ANSWER_LIST_MAX,
    TOOL_ANSWER_OVERFLOW_MAX_TOKENS,
    bound_for,
    next_from_next_step,
)
from agents_remember.worktrees.integration.landing_debt.format import stale_entries_answer
from agents_remember.worktrees.modules import record_landing as record_owner
from agents_remember.worktrees.modules.record_landing import _RecordPreconditions
from agents_remember.worktrees.services import (
    DEPENDENTS_STALE_CODE,
    STALE_AT_LANDING_CODE,
    LandingGateFinding,
    LandingGateVerdict,
    StaleDocumentsDebt,
    StaleEntryDebt,
)
from agents_remember.worktrees.worktree_contract import (
    WorktreeContract,
    load_contract,
    write_contract,
)
from mcp.types import TextContent
from test_knowledge_closeout_gate import ADMITTED, anchor_at, commit, invariant, sidecar
from test_record_landing import _commit_on, _fixture, _synced

from mcp import Client

STALE = STALE_AT_LANDING_CODE
FIRST_MSG = (
    "RLZ-A00001 of INV-AAAAAA is stale at the master's code commit "
    + "a" * 40
    + " (the anchor's blob is not the file's); the master's net diff "
    "changed its path and no row and re-anchor made it current"
)
SECOND_MSG = (
    "RLZ-B00001 of INV-BBBBBB is stale at the master's code commit "
    + "a" * 40
    + " (the anchor's blob is not the file's); the master's net diff "
    "changed its path and no row and re-anchor made it current"
)
FIRST_ENTRY = StaleEntryDebt("pkg/a.py", "RLZ-A00001", "INV-AAAAAA", FIRST_MSG)
SECOND_ENTRY = StaleEntryDebt("pkg/b.py", "RLZ-B00001", "INV-BBBBBB", SECOND_MSG)


def test_a_stale_only_refusal_is_recognised_and_no_other_is() -> None:
    f1 = LandingGateFinding(STALE_AT_LANDING_CODE, FIRST_ENTRY.path, FIRST_ENTRY.message)
    f2 = LandingGateFinding(STALE_AT_LANDING_CODE, SECOND_ENTRY.path, SECOND_ENTRY.message)
    dep = LandingGateFinding(DEPENDENTS_STALE_CODE, "dependents", "docs/a.md stale")
    assert LandingGateVerdict(
        findings=(f1, f2), stale_entries=(FIRST_ENTRY, SECOND_ENTRY)
    ).is_debt_only
    assert LandingGateVerdict(
        findings=(f1, dep),
        stale_entries=(FIRST_ENTRY,),
        stale_documents=StaleDocumentsDebt(count=1, documents=("docs/a.md",)),
    ).is_debt_only

    # One finding of another kind makes it a hard refusal again.
    other = LandingGateFinding("R22.3-markers", "pkg/a.py", "the marker is missing")
    assert not LandingGateVerdict(findings=(f1, other), stale_entries=(FIRST_ENTRY,)).is_debt_only

    # Uncomputable or unverifiable document staleness is never debt-only.
    assert not LandingGateVerdict(
        findings=(f1,),
        stale_entries=(FIRST_ENTRY,),
        stale_documents=StaleDocumentsDebt(count=0, documents=(), uncomputable="missing"),
    ).is_debt_only
    assert not LandingGateVerdict(findings=()).is_debt_only


def test_the_answer_and_the_record_keep_the_same_entries() -> None:
    answer = stale_entries_answer([FIRST_ENTRY, SECOND_ENTRY])
    assert answer["count"] == 2
    assert answer["record"] == ["pkg/a.py#RLZ-A00001", "pkg/b.py#RLZ-B00001"]
    assert "knowledge-maintenance leaf" in str(answer["remedy"])
    assert FIRST_ENTRY.key == "pkg/a.py#RLZ-A00001"

    with tempfile.TemporaryDirectory() as tmp:
        contract = _fixture(Path(tmp))
        kept = answer["record"]
        assert isinstance(kept, list)
        recorded = replace(contract, stale_entries=tuple(str(one) for one in kept))
        write_contract(recorded.contract_path, recorded)
        stored = load_contract(recorded.contract_path)
        assert stored.stale_entries == ("pkg/a.py#RLZ-A00001", "pkg/b.py#RLZ-B00001")
        text = recorded.contract_path.read_text(encoding="utf-8")
        assert "stale_entries: pkg/a.py#RLZ-A00001 | pkg/b.py#RLZ-B00001" in text

        # A contract without the cell round-trips as "no debt", not as an empty string entry.
        write_contract(contract.contract_path, contract)
        assert load_contract(contract.contract_path).stale_entries == ()


@pytest.mark.integration
@pytest.mark.parametrize("dry_run", [True, False])
def test_the_record_landing_tool_records_a_reconciled_source(tmp_path: Path, dry_run: bool) -> None:
    contract, landed, landed_memory = _landed_with_a_stale_entry(tmp_path)
    # Sync reconciles the landed source and moves the comparison base to its tip.
    contract = _synced(tmp_path, contract)
    answer = anyio.run(_record_tool, contract, landed, landed_memory, dry_run)

    assert answer["state"] == ("would-record" if dry_run else "recorded"), answer
    assert "staleEntries" not in answer
    stored = load_contract(contract.contract_path)
    assert stored.stale_entries == ()
    assert stored.integrated_code_commit == ("" if dry_run else landed)


@pytest.mark.integration
@pytest.mark.parametrize("dry_run", [True, False])
def test_the_record_landing_tool_names_the_entries_it_keeps(tmp_path: Path, dry_run: bool) -> None:
    contract, landed, landed_memory = _landed_with_a_stale_entry(tmp_path)
    memory = contract.memory_repo_path
    assert memory is not None
    request = record_owner._landing_request(contract, memory, landed, landed_memory)
    assert not isinstance(request, str), request
    outcome = record_owner.landing_gate_verdict(request)
    assert outcome.hard_refusal is None
    assert outcome.verdict is not None and outcome.verdict.is_debt_only
    assert len(outcome.verdict.stale_entries) == 1
    captured_verdict = outcome.verdict
    contract = _synced(tmp_path, contract)
    original_preconditions = record_owner._record_preconditions

    def with_debt(
        current: WorktreeContract,
        code_commit: str,
        memory_commit: str,
        *,
        checkpoint: bool = False,
    ) -> _RecordPreconditions:
        pre = original_preconditions(current, code_commit, memory_commit, checkpoint=checkpoint)
        assert pre.refusal is None, pre.refusal
        assert pre.targets
        debt_record = record_owner.build_debt_record(
            record_owner.DebtCaptureSpec(
                code_commit=code_commit,
                memory_commit=memory_commit,
                code_base=current.code_base_commit,
                memory_base=current.memory_base_commit,
                stale_entries=captured_verdict.stale_entries,
                stale_documents=captured_verdict.stale_documents,
                pre_pr_gate="bypassed",
            )
        )
        return _RecordPreconditions(
            targets=pre.targets,
            verdict=captured_verdict,
            debt_only=True,
            debt_record=debt_record,
        )

    config = load_config(contract.code_repo_path.parent / "settings.json")
    arguments = {"contract_path": str(contract.contract_path), "dry_run": dry_run}
    before = contract.contract_path.read_bytes()
    with (
        mock.patch.object(record_owner, "_record_preconditions", side_effect=with_debt),
        tool_call_context("worktree_record_landing", arguments, config=config),
    ):
        answer = worktree_record_landing_payload(
            config,
            str(contract.contract_path),
            landed=LandedCommits(landed, landed_memory),
            dry_run=dry_run,
        )

    saved = json.loads(Path(answer["log"]).read_text(encoding="utf-8"))
    state = "would-record" if dry_run else "recorded"
    assert saved["state"] == state
    expected_entries = stale_entries_answer(
        captured_verdict.stale_entries,
        pre_pr_gate="bypassed",
        repair_route=record_owner.DEFAULT_REPAIR_ROUTE,
    )
    assert saved["staleEntries"] == expected_entries
    assert saved["nextStep"]["nextTool"] == (
        "worktree_status" if dry_run else "lifecycle_finalize_task"
    )
    _assert_delivered_landing_fields(answer, saved)
    keys = [entry.key for entry in captured_verdict.stale_entries]
    assert keys == ["base.txt#RLZ-A00001"]
    stored = load_contract(contract.contract_path)
    assert stored.stale_entries == (() if dry_run else tuple(keys))
    assert stored.integrated_code_commit == ("" if dry_run else landed)
    if dry_run:
        assert contract.contract_path.read_bytes() == before


def _assert_delivered_landing_fields(answer: dict[str, Any], whole: dict[str, Any]) -> None:
    assert answer["state"] == whole["state"]
    is_cut = "cut" in answer
    if is_cut:
        assert answer["cut"]["log"] == answer["log"]
    if "next" in answer:
        step = whole["nextStep"]
        assert answer["next"]["summary"] == step["summary"]
        assert answer["next"]["tool"] == step["nextTool"]
        if "args" in answer["next"]:
            expected_args = step["nextArgs"]
            enclosure = expected_args.get("enclosure_path")
            if isinstance(enclosure, str) and enclosure == expected_args.get("contract_path"):
                # The delivered next step drops an enclosure_path that repeats
                # contract_path; the whole result keeps both.
                expected_args = {
                    key: value for key, value in expected_args.items() if key != "enclosure_path"
                }
                assert "enclosure_path" not in answer["next"]["args"]
            assert answer["next"]["args"] == expected_args
    expected_debt = whole["staleEntries"]
    for field, observed in answer.get("staleEntries", {}).items():
        expected = expected_debt[field]
        if field == "record" and is_cut:
            expected = expected[:TOOL_ANSWER_LIST_MAX]
        assert observed == expected


@pytest.mark.parametrize("state", ["would-record", "recorded"])
@pytest.mark.parametrize("delivery", ["whole", "ids", "named-omission", "count-only", "no-next"])
def test_record_landing_answer_shapes_fit_the_controlled_locator(state: str, delivery: str) -> None:
    debt = stale_entries_answer(_entries_for_delivery(delivery))
    whole = {
        "ok": True,
        "state": state,
        "nextStep": _next_step_for_state(state),
        "staleEntries": debt,
    }
    locator = _locator_for_delivery(state, delivery)
    answer = _complete_with_locator(whole, locator)

    assert answer["ok"] is True
    assert answer["log"] == locator
    _assert_delivered_landing_fields(answer, whole)
    _assert_next_delivery(answer, whole["nextStep"], delivery)
    assert answer["staleEntries"]["count"] == debt["count"]
    assert bound_for("worktree_record_landing") == 700
    assert TOOL_ANSWER_OVERFLOW_MAX_TOKENS == 400
    if delivery == "whole":
        assert "cut" not in answer
        assert "overflow" not in answer
        assert answer["staleEntries"] == debt
        assert count_response_tokens(answer) <= 700
        return

    assert answer["overflow"] is True
    assert answer["answerTokens"] > 700
    assert count_response_tokens(answer) <= TOOL_ANSWER_OVERFLOW_MAX_TOKENS
    _assert_id_delivery(answer, debt, delivery)


def _entries_for_delivery(delivery: str) -> list[StaleEntryDebt]:
    if delivery == "whole":
        return [FIRST_ENTRY]
    if delivery == "ids":
        # A long finding forces a cut without enlarging its ID.
        return [
            StaleEntryDebt(
                FIRST_ENTRY.path,
                FIRST_ENTRY.entry_id,
                FIRST_ENTRY.invariant_id,
                FIRST_ENTRY.message + " different source lines;" * 250,
            )
        ]
    entries = [FIRST_ENTRY]
    for index in range(TOOL_ANSWER_LIST_MAX + 1):
        path = f"{index}-" + "1234567890" * 16 + ".txt"
        entries.append(
            StaleEntryDebt(
                path, FIRST_ENTRY.entry_id, FIRST_ENTRY.invariant_id, FIRST_ENTRY.message
            )
        )
    return entries


def _next_step_for_state(state: str) -> dict[str, str]:
    if state == "would-record":
        return {
            "summary": (
                "Worktrees are ready; continue the wrapped workflow and satisfy the applicable "
                "closeout prerequisites before the next lifecycle transition."
            ),
            "nextTool": "worktree_status",
        }
    return {
        "summary": (
            "The landing is complete; the remaining move is finalizing the task edge, which "
            "reclaims the code and memory worktrees and reconciles the leaf document and its master row."
        ),
        "nextTool": "lifecycle_finalize_task",
    }


def _locator_for_delivery(state: str, delivery: str) -> str:
    if delivery == "count-only":
        # Leave room for the next step and count, with too little for a named omission.
        segments = 67 if state == "recorded" else 71
        return "/coordination" + "/qz" * segments + "/detail.json"
    if delivery == "no-next":
        # Match the width of a real 421-character locator with expensive path components.
        folder = "/coordination/" + "qz/" * 69
        suffix = "/detail.json"
        return folder + "x" * (421 - len(folder) - len(suffix)) + suffix
    return "/coordination/logs/mcp/detail.json"


def _complete_with_locator(whole: dict[str, Any], locator: str) -> dict[str, Any]:
    # Control the locator at the log I/O boundary. The shaper and tokenizer run unchanged.
    directory = Path(locator).parent
    recorded = tool_response._LoggedAnswer(locator, None, 0, directory)
    config = McpRuntimeConfig(
        config_path=directory / "settings.json",
        coordination_root=directory,
        workspace_root=directory,
        transcript_root=directory / "logs" / "mcp",
    )
    with (
        mock.patch.object(tool_response, "_record_answer_log", return_value=recorded),
        mock.patch.object(tool_response, "_append_answer_line", return_value=None),
    ):
        return tool_response.complete_tool_response("worktree_record_landing", whole, config=config)


def _assert_next_delivery(answer: dict[str, Any], step: dict[str, str], delivery: str) -> None:
    if delivery != "no-next":
        assert answer["next"] == next_from_next_step(step)
        return
    assert "next" not in answer
    assert len(answer["log"]) == 421
    without_debt = {
        key: answer[key] for key in ("ok", "overflow", "answerTokens", "state", "log", "cut")
    }
    assert "omittedFields" not in without_debt["cut"]
    assert (
        count_response_tokens({**without_debt, "next": next_from_next_step(step)})
        > TOOL_ANSWER_OVERFLOW_MAX_TOKENS
    )


def _assert_id_delivery(answer: dict[str, Any], debt: dict[str, Any], delivery: str) -> None:
    ids = answer["staleEntries"]
    if delivery == "ids":
        assert ids == {"count": debt["count"], "record": debt["record"]}
        assert "omittedFields" not in answer["cut"]
        return
    assert ids == {"count": debt["count"]}
    assert answer["droppedFields"] >= 1
    capped_size = count_response_tokens(
        {"staleEntries": {"record": debt["record"][:TOOL_ANSWER_LIST_MAX]}}
    )
    omission = [{"field": "staleEntries.record", "sizeTokens": capped_size}]
    if delivery == "named-omission":
        assert answer["cut"]["omittedFields"] == omission
    elif delivery == "count-only":
        assert "omittedFields" not in answer["cut"]
        with_name = {**answer, "cut": {**answer["cut"], "omittedFields": omission}}
        assert count_response_tokens(with_name) > TOOL_ANSWER_OVERFLOW_MAX_TOKENS


@pytest.mark.integration
@pytest.mark.parametrize("dry_run", [True, False])
def test_stale_entry_debt_does_not_skip_the_recorded_master_chain(
    tmp_path: Path, dry_run: bool
) -> None:
    contract, landed, landed_memory = _landed_with_a_stale_entry(tmp_path)
    before = contract.contract_path.read_bytes()

    answer = anyio.run(_record_tool, contract, landed, landed_memory, dry_run)

    assert answer["state"] == "refused", answer
    assert answer["code"] == "knowledge-gate-refused", answer
    assert "code ref adds history beyond the exact leaf landing chain" in str(
        answer.get("summary")
    ), answer
    assert "staleEntries" not in answer
    assert contract.contract_path.read_bytes() == before


def _landed_with_a_stale_entry(root: Path) -> tuple[WorktreeContract, str, str]:
    contract = _fixture(root)
    memory = contract.memory_repo_path
    assert memory is not None
    anchor = anchor_at(
        contract.code_repo_path,
        "base.txt",
        {"kind": "file"},
        (contract.code_repo_path / "base.txt").read_bytes(),
    )
    _git(memory, "switch", "super")
    _git(memory, "config", "user.email", "fixture@example.invalid")
    _git(memory, "config", "user.name", "gate fixture")
    commit(
        memory,
        {
            "knowledge/invariants/INV-AAAAAA-base.json": invariant(
                "INV-AAAAAA", "The base value is preserved.", admission=ADMITTED
            ),
            "onboarding/base.txt.md": "# Base value\n",
            "onboarding/base.txt.json": sidecar(
                "base.txt",
                [
                    {
                        "id": "RLZ-A00001",
                        "invariant": "INV-AAAAAA",
                        "anchor": anchor,
                        "role": "primary-authority",
                        "rationale": "The file defines the base value.",
                    }
                ],
            ),
        },
        trailer=contract.code_base_commit,
    )
    contract = _synced(root, contract)
    # Keep the contract's source as the repository default, as ordinary recording fixtures do.
    landed = _commit_on(contract.code_repo_path, "super", "base.txt")
    _git(memory, "switch", "super")
    landed_memory = commit(memory, {}, trailer=landed)
    return contract, landed, landed_memory


async def _record_tool(
    contract: WorktreeContract, landed: str, landed_memory: str, dry_run: bool
) -> dict[str, object]:
    config = load_config(contract.code_repo_path.parent / "settings.json")
    server = create_server(config)
    async with Client(server, mode="legacy") as client:
        result = await client.call_tool(
            "worktree_record_landing",
            {
                "contract_path": contract.contract_path.as_posix(),
                "landed_code_commit": landed,
                "landed_memory_content_commit": landed_memory,
                "dry_run": dry_run,
            },
        )
    assert result.is_error is False, result
    text = next(block.text for block in result.content if isinstance(block, TextContent))
    return json.loads(text)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.email=ar@example.invalid", "-c", "user.name=AR", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()
