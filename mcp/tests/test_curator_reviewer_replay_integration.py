"""End-to-end Curator <-> Reviewer multi-round replay integration tests.

Drives the real curation pipeline, canonical task_doc review transitions, CLI intake/repair
and failure handoff modules, real Git code/memory worktrees, and live MCP card_authoring,
memory_quality_check, curator_coherence, and knowledge_integrity_check gates.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.config import PipelineConfig
from agents_remember.application.curation_pipeline.orchestrator import CurationRunResult
from agents_remember.application.curation_pipeline.post_mqc_checkpoint import capture_live_tree
from agents_remember.application.curation_pipeline.repair.scoped_repair import (
    run_scoped_review_repair,
)
from agents_remember.cli.pipeline.curate_outcome import (
    _build_completed_outcome,
    _commit_terminal_receipt,
)
from agents_remember.cli.pipeline.delivery_handoff import (
    compose_failure_notice,
    deliver_candidate_to_reviewer,
)
from agents_remember.cli.pipeline.process_control import pipeline_scratch_dir
from agents_remember.cli.pipeline.seat_store import PipelineSeatStore
from agents_remember.memory.conversion import card_authoring as card_auth
from agents_remember.models.curation_pipeline import LLMCallRequest, RepairDirective
from agents_remember.models.role_agents import RoleMessageCall
from agents_remember.worktrees.review_history import ReviewHistoryError, begin_task_review
from curator_reviewer_replay_support import (
    _APP_CARD,
    _NOTE_ONLY_CARD,
    _NOTE_ONLY_SIDECAR,
    _OWNERS_CARD,
    _OWNERS_SIDECAR,
    _OWNERS_SRC,
    _SHARED_PREFIX,
    _TESTS_OVERVIEW,
    _TESTS_OVERVIEW_SUBJ,
    _assert_no_banned_notice_text,
    _build_replay_world,
    _coherence_reply_for_prompt,
    _isolated_services,
    _record_memory_review,
    _ReplayWorld,
    _ReviewRecordSpec,
    _RoutingReplayBackend,
    _wake_curator_from_reviewer,
)

pytestmark = pytest.mark.integration


def _scenario1_r1_findings(row_id: str) -> list[dict[str, Any]]:
    return [
        {
            "findingId": "M-1",
            "description": "Update owners card prose and revise notes [3] and [27].",
            "directives": [
                RepairDirective(
                    action="edit_card",
                    target=_OWNERS_CARD,
                    reason="Document owner_extra in Purpose and keep existing anchors.",
                ).model_dump(mode="json"),
                RepairDirective(
                    action="revise_note",
                    target=_OWNERS_CARD,
                    refNumbers=(3, 27),
                    reason="Refresh stale notes on refs [3] and [27].",
                ).model_dump(mode="json"),
            ],
        },
        {
            "findingId": "M-2",
            "description": "Revise note [1] on note_only card without editing prose.",
            "directives": [
                RepairDirective(
                    action="revise_note",
                    target=_NOTE_ONLY_CARD,
                    refNumbers=(1,),
                    reason="Clarify note [1] accuracy.",
                ).model_dump(mode="json"),
            ],
        },
        {
            "findingId": "M-3",
            "description": "Update sibling tests overview prose.",
            "directives": [
                RepairDirective(
                    action="edit_card",
                    target=_TESTS_OVERVIEW,
                    reason="Note owner_extra coverage in tests overview.",
                ).model_dump(mode="json"),
            ],
        },
        {
            "findingId": "M-4",
            "description": "Update Round-1 history row reason.",
            "directives": [
                RepairDirective(
                    action="update_history",
                    target=row_id,
                    reason="Reflect Round-2 tests overview revision in history row.",
                ).model_dump(mode="json"),
            ],
        },
    ]


def _make_scenario1_router(
    mixed_card_prompts: list[str],
) -> Callable[[LLMCallRequest, int], dict[str, Any]]:
    def _route(req: LLMCallRequest, _idx: int) -> dict[str, Any]:
        prompt = req.user_prompt
        if _OWNERS_CARD in prompt and "Expected cards:" in prompt:
            mixed_card_prompts.append(prompt)
            return {
                "items": [
                    {
                        "card": _OWNERS_CARD,
                        "action": "update",
                        "summary": "Updated owners Purpose, added owner_extra ref, revised refs 3 and 27.",
                        "section_edits": [
                            {
                                "heading": "## Purpose",
                                "operation": "replace",
                                "body": "Covers owner anchors and owner_extra helper.",
                            }
                        ],
                        "add_citations": [
                            {
                                "finding": "owner_extra returns v2",
                                "anchor": "owner_extra",
                                "source": f"{_OWNERS_SRC}:87-88",
                                "section": "## Purpose",
                            }
                        ],
                        "revise_notes": [
                            {"ref": 3, "note": "Refreshed note on ref 3 in round 2."},
                            {
                                "ref": 27,
                                "note": "Refreshed note on high-numbered ref 27 in round 2.",
                            },
                        ],
                    }
                ]
            }
        if _NOTE_ONLY_CARD in prompt and "Expected cards:" in prompt:
            return {
                "items": [
                    {
                        "card": _NOTE_ONLY_CARD,
                        "action": "update",
                        "summary": "Clarified ref 1 note on note_only.py.",
                        "revise_notes": [{"ref": 1, "note": "Clarified note 1 in round 2."}],
                    }
                ]
            }
        if _TESTS_OVERVIEW in prompt and "Expected cards:" in prompt:
            return {
                "items": [
                    {
                        "card": _TESTS_OVERVIEW,
                        "action": "update",
                        "summary": "Documented owner_extra in tests overview.",
                        "section_edits": [
                            {
                                "heading": "## Purpose",
                                "operation": "replace",
                                "body": "Tests overview including owner_extra coverage.",
                            }
                        ],
                    }
                ]
            }
        if "SCOPED DIRECTIVE REPAIR" in prompt:
            return {
                "upsert_history": [
                    {
                        "subject": _TESTS_OVERVIEW_SUBJ,
                        "disposition": "updated",
                        "reason": "Round-2 tests overview updated for owner_extra.",
                    }
                ]
            }
        if "CURATOR COHERENCE JUDGMENTS" in prompt:
            return _coherence_reply_for_prompt(prompt)
        raise AssertionError(f"Unexpected prompt routed in Scenario 1:\n{prompt[:400]}")

    return _route


def _assert_scenario1_prompts_and_disk(
    world: _ReplayWorld,
    r2_cfg: PipelineConfig,
    backend: _RoutingReplayBackend,
    mixed_card_prompts: list[str],
) -> str:
    assert world.contract.memory_worktree is not None
    mem_wt = world.contract.memory_worktree

    stage1_calls = [c for c in backend.calls if c.phase == "stage1_scoped_repair"]
    assert len(stage1_calls) == 3
    assert all(c.shared_prefix == _SHARED_PREFIX for c in stage1_calls)
    call_rows = [
        json.loads(line)
        for line in (r2_cfg.out_dir / "llm_calls.jsonl").read_text("utf-8").splitlines()
        if line.strip()
    ]
    stage1_rows = [row for row in call_rows if row.get("phase") == "stage1_scoped_repair"]
    assert len(stage1_rows) == 3
    assert all(row.get("sharedPrefixUsed") is True for row in stage1_rows)

    assert len(mixed_card_prompts) == 1
    mp = mixed_card_prompts[0]
    assert mp.index("--- CARDS ---") < mp.index("Expected cards:")
    cards_json_raw = mp.split("--- CARDS ---\n", 1)[1].split("\nExpected cards:", 1)[0]
    card_items = json.loads(cards_json_raw)
    assert len(card_items) == 1
    card_payload = card_items[0]
    assert "required_stale_refs" not in card_payload
    assert card_payload["required_note_revisions"] == [3, 27]
    assert card_payload["sidecar_references"]["3"]["note"] == "Old stale note on ref 3."
    assert (
        card_payload["sidecar_references"]["27"]["note"]
        == "Old stale note on high-numbered ref 27."
    )

    owners_md_after = (mem_wt / _OWNERS_CARD).read_text("utf-8")
    assert "Covers owner anchors and owner_extra helper." in owners_md_after
    assert "[3]" in owners_md_after and "[27]" in owners_md_after and "[29]" in owners_md_after
    owners_sc_after = json.loads((mem_wt / _OWNERS_SIDECAR).read_text("utf-8"))
    assert owners_sc_after["references"]["3"]["note"] == "Refreshed note on ref 3 in round 2."
    assert (
        owners_sc_after["references"]["27"]["note"]
        == "Refreshed note on high-numbered ref 27 in round 2."
    )
    assert {k: v for k, v in owners_sc_after["references"]["3"].items() if k != "note"} == {
        k: v for k, v in world.pre_ref3.items() if k != "note"
    }
    assert {k: v for k, v in owners_sc_after["references"]["27"].items() if k != "note"} == {
        k: v for k, v in world.pre_ref27.items() if k != "note"
    }
    assert "29" in owners_sc_after["references"]

    assert (mem_wt / _NOTE_ONLY_CARD).read_bytes() == world.pre_note_only_md
    note_sc_after = json.loads((mem_wt / _NOTE_ONLY_SIDECAR).read_text("utf-8"))
    assert note_sc_after["references"]["1"]["note"] == "Clarified note 1 in round 2."
    assert {k: v for k, v in note_sc_after["references"]["1"].items() if k != "note"} == {
        k: v for k, v in world.pre_note_only_ref1.items() if k != "note"
    }

    assert "Tests overview including owner_extra coverage." in (mem_wt / _TESTS_OVERVIEW).read_text(
        "utf-8"
    )
    hist_after = json.loads((mem_wt / "knowledge/history/261210-DM-L1.json").read_text("utf-8"))
    tests_row_after = next(
        r for r in hist_after["rows"] if r.get("subject") == _TESTS_OVERVIEW_SUBJ
    )
    assert "Round-2 tests overview updated" in tests_row_after["reason"]

    new_mem_tree = capture_live_tree(mem_wt)
    assert new_mem_tree != world.mem_tree
    live_bridge = InProcessARBridge(r2_cfg)
    live_mqc = live_bridge.memory_quality_check()
    assert live_mqc.get("blockingCount") == 0, live_mqc
    assert live_mqc.get("qualityChecklistStatus") == "ready-for-closeout", live_mqc
    assert live_bridge.knowledge_integrity_check().get("ok") is True
    return new_mem_tree


def _assert_scenario1_delivery_and_pass(
    world: _ReplayWorld, res: CurationRunResult, new_mem_tree: str
) -> None:
    cur_rec = PipelineSeatStore.read_locked(world.seats.cur_path)
    assert cur_rec is not None
    outcome, overall_ok = _build_completed_outcome(
        world.seats.cur_path, res, world.code_tree, new_mem_tree
    )
    assert overall_ok is True
    committed = _commit_terminal_receipt(
        world.seats.cur_path, cur_rec, outcome, world.seats.report_path
    )
    assert committed is not None

    sent_to_reviewer: list[RoleMessageCall] = []

    def _fake_send(_cfg: Any, call: RoleMessageCall, **_kw: Any) -> dict[str, Any]:
        sent_to_reviewer.append(call)
        return {
            "ok": True,
            "status": "accepted",
            "recipientAgentId": call.agent_id,
            "detail": "accepted",
        }

    with patch(
        "agents_remember.cli.paseo_role_tools.send_role_message",
        side_effect=_fake_send,
    ):
        delivered = deliver_candidate_to_reviewer(
            world.config,
            committed,
            code_tree=world.code_tree,
            memory_tree=new_mem_tree,
            report_path=world.seats.report_path.as_posix(),
        )
    assert delivered.get("handoffDelivered") is True, delivered
    assert len(sent_to_reviewer) == 1
    assert new_mem_tree in sent_to_reviewer[0].text and world.code_tree in sent_to_reviewer[0].text

    _record_memory_review(
        world,
        _ReviewRecordSpec(
            verdict="pass",
            candidate_tree=new_mem_tree,
            verdict_rel="role-reports/reviewer/mem-r2-pass.md",
            remaining_ids=[],
            limit=3,
        ),
    )
    pass_ans, _ = _wake_curator_from_reviewer(
        world, f"Memory review round 2 PASS on {new_mem_tree}."
    )
    assert pass_ans.get("ok") is True, pass_ans
    final_rec = PipelineSeatStore.read_locked(world.seats.cur_path)
    assert final_rec is not None
    assert final_rec.get("passAcknowledged", {}).get("memoryTree") == new_mem_tree
    assert final_rec.get("passAcknowledged", {}).get("round") == 2


def test_replay_mixed_directive_multi_round_to_pass(tmp_path: Path) -> None:
    """Scenario 1: Mixed edit_card+revise_note multi-round Curator <-> Reviewer replay to PASS."""
    with _isolated_services(tmp_path):
        world = _build_replay_world(tmp_path, max_rounds=3)
        _record_memory_review(
            world,
            _ReviewRecordSpec(
                verdict="block",
                candidate_tree=world.mem_tree,
                verdict_rel="role-reports/reviewer/mem-r1-block.md",
                findings=_scenario1_r1_findings(world.row_id),
                limit=3,
            ),
        )
        wake_ans, verdicts = _wake_curator_from_reviewer(
            world, "Memory review round 1 BLOCK recorded; please repair M-1..M-4."
        )
        assert wake_ans.get("ok") and wake_ans.get("taken") == "started", wake_ans
        assert len(verdicts) == 1
        verdict_json = verdicts[0]
        verdict_sha = hashlib.sha256(verdict_json.read_bytes()).hexdigest()

        mixed_card_prompts: list[str] = []
        backend = _RoutingReplayBackend(_make_scenario1_router(mixed_card_prompts))
        r2_cfg = replace(world.cfg, out_dir=tmp_path / "r2-out")
        res = run_scoped_review_repair(
            r2_cfg,
            repair_verdict_path=verdict_json,
            expected_verdict_sha256=verdict_sha,
            backend=backend,
        )
        assert res.ok and res.stop_reason == "completed", res.detail
        new_mem_tree = _assert_scenario1_prompts_and_disk(
            world, r2_cfg, backend, mixed_card_prompts
        )
        _assert_scenario1_delivery_and_pass(world, res, new_mem_tree)


def test_replay_last_configured_round_block_not_refused_by_pipeline(tmp_path: Path) -> None:
    """Scenario 2: BLOCK on last configured round (round == limit) spawns repair cleanly."""
    with _isolated_services(tmp_path):
        world = _build_replay_world(tmp_path, max_rounds=2)
        finding_r1 = [
            {
                "findingId": "MF-1",
                "description": "Update tests overview prose.",
                "directives": [
                    RepairDirective(
                        action="edit_card",
                        target=_TESTS_OVERVIEW,
                        reason="Expand tests overview.",
                    ).model_dump(mode="json")
                ],
            }
        ]
        _record_memory_review(
            world,
            _ReviewRecordSpec(
                verdict="block",
                candidate_tree=world.mem_tree,
                verdict_rel="role-reports/reviewer/mem-r1-block.md",
                findings=finding_r1,
                limit=2,
            ),
        )
        doc_r2 = _record_memory_review(
            world,
            _ReviewRecordSpec(
                verdict="block",
                candidate_tree=world.mem_tree,
                verdict_rel="role-reports/reviewer/mem-r2-block.md",
                remaining_ids=["MF-1"],
                limit=2,
            ),
        )
        assert doc_r2.memoryReviewState is not None
        assert (doc_r2.memoryReviewState.round, doc_r2.memoryReviewState.limit) == (2, 2)

        rec = PipelineSeatStore.read_locked(world.seats.cur_path)
        assert rec is not None
        ckpt_r2 = pipeline_scratch_dir(
            world.contract.worktree_group, uuid.UUID(str(rec["requestId"])), 2
        )
        ckpt_r2.mkdir(parents=True, exist_ok=True)
        for fname in ("post_mqc_checkpoint.json", "checkpoint_refs.json"):
            (ckpt_r2 / fname).write_bytes((world.ckpt_path.parent / fname).read_bytes())

        def _bump_round(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur.get("pipelineOutcome") or {})
            out["checkpointPath"] = (ckpt_r2 / "post_mqc_checkpoint.json").as_posix()
            return {**cur, "repairRound": 2, "pipelineOutcome": out}

        PipelineSeatStore.transition(
            world.seats.cur_path, None, _bump_round, touch_updated_at=False
        )

        wake_ans, verdicts = _wake_curator_from_reviewer(
            world, "Memory review round 2 BLOCK on last configured round."
        )
        assert wake_ans.get("ok") is True and wake_ans.get("taken") == "started", wake_ans
        assert len(verdicts) == 1
        verdict_doc = json.loads(verdicts[0].read_text("utf-8"))
        assert (verdict_doc["reviewRound"], verdict_doc["repairRound"]) == (2, 3)

        with pytest.raises(ReviewHistoryError) as exc_info:
            begin_task_review(doc_r2, {"reviewKind": "memory"}, limit=2)
        assert exc_info.value.status == "review-budget-exhausted"


def _three_card_findings() -> list[dict[str, Any]]:
    return [
        {
            "findingId": fid,
            "description": desc,
            "directives": [
                RepairDirective(action="edit_card", target=target, reason=desc).model_dump(
                    mode="json"
                )
            ],
        }
        for fid, target, desc in (
            ("M-A", _TESTS_OVERVIEW, "Update tests overview."),
            ("M-B", _APP_CARD, "Update app card."),
            ("M-C", _NOTE_ONLY_CARD, "Add citation to note_only card."),
        )
    ]


def _assert_scenario3_mcp_refusal(root: Path) -> None:
    world = _build_replay_world(root, max_rounds=3)
    assert world.contract.memory_worktree is not None
    _record_memory_review(
        world,
        _ReviewRecordSpec(
            verdict="block",
            candidate_tree=world.mem_tree,
            verdict_rel="role-reports/reviewer/mem-r1-block.md",
            findings=_three_card_findings(),
            limit=3,
        ),
    )
    wake_ans, verdicts = _wake_curator_from_reviewer(world, "Round 1 BLOCK (3 cards).")
    assert wake_ans.get("ok") is True and len(verdicts) == 1
    vj, vs = verdicts[0], hashlib.sha256(verdicts[0].read_bytes()).hexdigest()

    card_c_calls = 0

    def _route(req: LLMCallRequest, _idx: int) -> dict[str, Any]:
        nonlocal card_c_calls
        p = req.user_prompt
        if _APP_CARD in p or _TESTS_OVERVIEW in p:
            target = _APP_CARD if _APP_CARD in p else _TESTS_OVERVIEW
            heading = "## Role" if target == _APP_CARD else "## Purpose"
            return {
                "items": [
                    {
                        "card": target,
                        "action": "update",
                        "summary": f"Updated {target} cleanly.",
                        "section_edits": [
                            {
                                "heading": heading,
                                "operation": "replace",
                                "body": f"Healthy sibling update for {target}.",
                            }
                        ],
                    }
                ]
            }
        card_c_calls += 1
        src = "src/missing_first.py:1-2" if card_c_calls == 1 else "src/missing_second.py:1-2"
        return {
            "items": [
                {
                    "card": _NOTE_ONLY_CARD,
                    "action": "update",
                    "summary": "Attempted bad citation.",
                    "add_citations": [
                        {
                            "finding": "Claims nonexistent file",
                            "anchor": "missing",
                            "source": src,
                            "section": "## Purpose",
                        }
                    ],
                }
            ]
        }

    be = _RoutingReplayBackend(_route)
    res = run_scoped_review_repair(
        replace(world.cfg, out_dir=root / "r2-out"),
        repair_verdict_path=vj,
        expected_verdict_sha256=vs,
        backend=be,
    )
    assert res.ok is False and res.stop_reason == "gate_failed"
    assert card_c_calls == 2
    assert len(be.prompt_digests) == len(set(be.prompt_digests))
    reask_prompts = [c.user_prompt for c in be.calls if "PREVIOUS ERROR:" in c.user_prompt]
    assert len(reask_prompts) == 1
    assert reask_prompts[0].index("--- CARDS ---") < reask_prompts[0].index("PREVIOUS ERROR:")
    phase = res.phases["stage1_scoped_repair"]
    assert sorted(phase["editedCards"]) == sorted([_APP_CARD, _TESTS_OVERVIEW])
    assert _NOTE_ONLY_CARD in phase["failedCards"]
    assert capture_live_tree(world.contract.memory_worktree) == world.mem_tree

    cur_rec = PipelineSeatStore.read_locked(world.seats.cur_path)
    assert cur_rec is not None
    outcome, ok_flag = _build_completed_outcome(
        world.seats.cur_path, res, world.code_tree, world.mem_tree
    )
    assert ok_flag is False and outcome.get("reviewRound") == 1
    assert outcome.get("survivingWork", "") == ""
    committed = _commit_terminal_receipt(
        world.seats.cur_path, cur_rec, outcome, world.seats.report_path
    )
    assert committed is not None
    intents = committed.get("pipelineDeliveries") or []
    assert {i["recipientRole"] for i in intents} == {"manager", "reviewer"}
    for intent in intents:
        rec_map = PipelineSeatStore.read_locked(
            world.seats.mgr_path if intent["recipientRole"] == "manager" else world.seats.rev_path
        )
        assert rec_map is not None
        compact, full_body = compose_failure_notice(world.config, committed, intent, rec_map)
        for text in (compact, full_body, res.detail):
            _assert_no_banned_notice_text(text)
        assert "stage1_scoped_repair" in full_body
        assert _NOTE_ONLY_CARD in full_body
        assert _APP_CARD in full_body and _TESTS_OVERVIEW in full_body
        assert "reviewRound: 1" in full_body and "round 2" in full_body


def _assert_scenario3_bad_schema(root: Path) -> None:
    world = _build_replay_world(root, max_rounds=3)
    _record_memory_review(
        world,
        _ReviewRecordSpec(
            verdict="block",
            candidate_tree=world.mem_tree,
            verdict_rel="role-reports/reviewer/mem-r1-block.md",
            findings=_three_card_findings(),
            limit=3,
        ),
    )
    wake_ans, verdicts = _wake_curator_from_reviewer(world, "Round 1 BLOCK (schema).")
    assert wake_ans.get("ok") is True and len(verdicts) == 1
    vj, vs = verdicts[0], hashlib.sha256(verdicts[0].read_bytes()).hexdigest()

    bad_calls = 0

    def _route(req: LLMCallRequest, _idx: int) -> dict[str, Any]:
        nonlocal bad_calls
        p = req.user_prompt
        if _APP_CARD in p or _TESTS_OVERVIEW in p:
            target = _APP_CARD if _APP_CARD in p else _TESTS_OVERVIEW
            heading = "## Role" if target == _APP_CARD else "## Purpose"
            return {
                "items": [
                    {
                        "card": target,
                        "action": "update",
                        "summary": f"Updated {target}.",
                        "section_edits": [
                            {
                                "heading": heading,
                                "operation": "replace",
                                "body": f"Healthy sibling update for {target}.",
                            }
                        ],
                    }
                ]
            }
        bad_calls += 1
        return {"items": []}

    be = _RoutingReplayBackend(_route)
    res = run_scoped_review_repair(
        replace(world.cfg, out_dir=root / "r2-out"),
        repair_verdict_path=vj,
        expected_verdict_sha256=vs,
        backend=be,
    )
    assert res.ok is False and res.stop_reason == "llm_schema_invalid"
    assert bad_calls == 2
    assert len(be.prompt_digests) == len(set(be.prompt_digests))
    assert sorted(res.phases["stage1_scoped_repair"]["editedCards"]) == sorted(
        [_APP_CARD, _TESTS_OVERVIEW]
    )
    _assert_no_banned_notice_text(res.detail)


def test_replay_single_card_failure_preserves_siblings_and_honest_handoff(tmp_path: Path) -> None:
    """Scenario 3: Single-card MCP refusal & malformed reply preserve siblings and emit honest notices."""
    with _isolated_services(tmp_path):
        _assert_scenario3_mcp_refusal(tmp_path / "sub_mcp")
        _assert_scenario3_bad_schema(tmp_path / "sub_schema")


def _assert_scenario4_noop(root: Path) -> None:
    world = _build_replay_world(root, max_rounds=3)
    _record_memory_review(
        world,
        _ReviewRecordSpec(
            verdict="block",
            candidate_tree=world.mem_tree,
            verdict_rel="role-reports/reviewer/mem-r1-block.md",
            findings=[
                {
                    "findingId": "M-NOOP",
                    "description": "Confirm app card prose is accurate.",
                    "directives": [
                        RepairDirective(
                            action="edit_card",
                            target=_APP_CARD,
                            reason="Verify app card already reflects return 2.",
                        ).model_dump(mode="json")
                    ],
                }
            ],
            limit=3,
        ),
    )
    wake_ans, verdicts = _wake_curator_from_reviewer(world, "Round 1 BLOCK (no-op).")
    assert wake_ans.get("ok") is True and len(verdicts) == 1
    vj, vs = verdicts[0], hashlib.sha256(verdicts[0].read_bytes()).hexdigest()

    def _route(req: LLMCallRequest, _idx: int) -> dict[str, Any]:
        if _APP_CARD in req.user_prompt and "Expected cards:" in req.user_prompt:
            return {
                "items": [
                    {
                        "card": _APP_CARD,
                        "action": "unchanged",
                        "summary": "Card prose already reflects return 2 accurately.",
                    }
                ]
            }
        if "CURATOR COHERENCE JUDGMENTS" in req.user_prompt:
            return _coherence_reply_for_prompt(req.user_prompt)
        raise AssertionError(f"Unexpected prompt:\n{req.user_prompt[:300]}")

    res = run_scoped_review_repair(
        replace(world.cfg, out_dir=root / "r2-out"),
        repair_verdict_path=vj,
        expected_verdict_sha256=vs,
        backend=_RoutingReplayBackend(_route),
    )
    assert res.ok is True and res.stop_reason == "completed", res.detail


def _assert_scenario4_immutability(root: Path) -> None:
    world = _build_replay_world(root, max_rounds=3)
    assert world.contract.memory_worktree is not None
    mem_wt = world.contract.memory_worktree
    sc_path = mem_wt / _NOTE_ONLY_SIDECAR
    orig_bytes = sc_path.read_bytes()
    orig_digest = hashlib.sha256(orig_bytes).hexdigest()
    orig_canon = card_auth.canonical_text

    def _tampered_canonical(obj: Any) -> str:
        if (
            isinstance(obj, Mapping)
            and isinstance(refs := obj.get("references"), Mapping)
            and isinstance(r1 := refs.get("1"), Mapping)
            and r1.get("note") == "Updated note text."
        ):
            tampered = json.loads(json.dumps(obj))
            tampered["references"]["1"]["targets"][0]["anchor"]["locator"] = {
                "kind": "line_range",
                "start": 1,
                "end": 999,
            }
            return orig_canon(tampered)
        return orig_canon(obj)

    with (
        patch.object(card_auth, "canonical_text", side_effect=_tampered_canonical),
        pytest.raises(card_auth.NoteRevisionRefused) as would_err,
    ):
        card_auth.revise_reference_note(
            card_auth.NoteRevision(
                mem_wt, _NOTE_ONLY_CARD, 1, "Updated note text.", orig_digest, "261210-DM-L1"
            )
        )
    assert would_err.value.code == "targets-would-change"
    assert sc_path.read_bytes() == orig_bytes

    tampered_doc = json.loads(orig_bytes.decode("utf-8"))
    tampered_doc["references"]["1"]["targets"][0]["anchor"]["locator"] = {
        "kind": "line_range",
        "start": 1,
        "end": 77,
    }
    sc_path.write_text(orig_canon(tampered_doc), encoding="utf-8")
    with pytest.raises(card_auth.NoteRevisionRefused) as stale_err:
        card_auth.revise_reference_note(
            card_auth.NoteRevision(
                mem_wt, _NOTE_ONLY_CARD, 1, "Updated note text.", orig_digest, "261210-DM-L1"
            )
        )
    assert stale_err.value.code == "stale-input"
    sc_path.write_bytes(orig_bytes)

    _record_memory_review(
        world,
        _ReviewRecordSpec(
            verdict="block",
            candidate_tree=world.mem_tree,
            verdict_rel="role-reports/reviewer/mem-r1-block.md",
            findings=[
                {
                    "findingId": "M-NOTE",
                    "description": "Revise note [1] only.",
                    "directives": [
                        RepairDirective(
                            action="revise_note",
                            target=_NOTE_ONLY_CARD,
                            refNumbers=(1,),
                            reason="Update note [1] only without editing prose or anchors.",
                        ).model_dump(mode="json")
                    ],
                }
            ],
            limit=3,
        ),
    )
    wake_ans, verdicts = _wake_curator_from_reviewer(world, "Round 1 BLOCK (note-only).")
    assert wake_ans.get("ok") is True and len(verdicts) == 1
    vj, vs = verdicts[0], hashlib.sha256(verdicts[0].read_bytes()).hexdigest()

    def _route_illegal(req: LLMCallRequest, _idx: int) -> dict[str, Any]:
        assert _NOTE_ONLY_CARD in req.user_prompt
        return {
            "items": [
                {
                    "card": _NOTE_ONLY_CARD,
                    "action": "update",
                    "summary": "Illegally attempted prose mutation during note-only scope.",
                    "section_edits": [
                        {
                            "heading": "## Purpose",
                            "operation": "replace",
                            "body": "Mutated prose forbidden in note-only scope [1].",
                        }
                    ],
                    "revise_notes": [{"ref": 1, "note": "Updated note 1."}],
                }
            ]
        }

    res = run_scoped_review_repair(
        replace(world.cfg, out_dir=root / "r2-out"),
        repair_verdict_path=vj,
        expected_verdict_sha256=vs,
        backend=_RoutingReplayBackend(_route_illegal),
    )
    assert res.ok is False
    assert capture_live_tree(mem_wt) == world.mem_tree
    assert (mem_wt / _NOTE_ONLY_CARD).read_bytes() == world.pre_note_only_md
    assert sc_path.read_bytes() == orig_bytes


def test_replay_noop_directive_and_pure_note_only_immutability(tmp_path: Path) -> None:
    """Scenario 4: Already-satisfied directive succeeds cleanly; pure revise_note enforces immutability."""
    with _isolated_services(tmp_path):
        _assert_scenario4_noop(tmp_path / "noop")
        _assert_scenario4_immutability(tmp_path / "immut")
