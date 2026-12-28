"""MIK-R42: real child/source/read parity, explicit failures and native process reclamation."""

from __future__ import annotations

import asyncio
import json
import math
import os
import subprocess
import sys
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import pytest
from agents_remember.application import (
    review_leaf_view_memo,
    review_rename_inference,
    review_source_inventory,
    review_tree_comparison,
    review_tree_knowledge,
)
from agents_remember.application.knowledge_worklist import code, onboarding_trace
from agents_remember.application.knowledge_worklist import leaf as worklist_leaf
from agents_remember.application.knowledge_worklist.leaf import (
    CandidateTrees,
    CapturedBase,
    leaf_worklist,
)
from agents_remember.application.reviewer_worklist_child import isolated_leaf_worklist
from agents_remember.kernel import reviewer_worklist_process as process_owner
from agents_remember.kernel.git_command import DIFF_PREFIX_OPTIONS, PARSED_DIFF_OPTIONS
from agents_remember.kernel.read_cancellation import BuildToken, ReadCancelled, cancellable_read
from agents_remember.kernel.recorded_reads import (
    recorded_reads,
)
from agents_remember.memory.knowledge.diff_display import TREE_DIFF_COMMAND, TreeSide
from agents_remember.models.knowledge.base import PROSE_MAX_LENGTH, REFERENCE_MAX_LENGTH
from agents_remember.models.knowledge.review import ReviewRefusal
from agents_remember.models.knowledge.review_trees import ReviewTreesResult
from agents_remember.serving import build_info
from agents_remember.serving.build_info import process_serving_build
from agents_remember.serving.review_trees import register_review_trees_route
from agents_remember_test_support.testing.review_git_trees import (
    CODE_FILE,
    CODE_V1,
    LEAF,
    MASTER,
    REPO,
    World,
    _repository,
    commit,
)
from agents_remember_test_support.testing.waits import (
    HANG_GUARD_SECONDS,
    wait_until,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from reviewer_leaf_view_support import direct_leaf_view, observe_child
from reviewer_worklist_process_test_support import (
    _BLOCKED_GIT,
    _PARENT,
    _alive,
    _all_children,
    _children,
    _wait_gone,
    busy_default_executor,
    controlled_worklist_clock,
    held_child_script,
    joined_requesters,
)
from reviewer_worklist_process_test_support import (
    LIFETIME_CHILD as _LIFETIME_CHILD,
)
from reviewer_worklist_process_test_support import (
    WORKLIST_REPLY as _REPLY,
)
from test_review_git_trees import world  # noqa: F401 - fixture
from test_review_read_latency import _body, _live, _ports, _query, _unconverted_base
from test_reviewer_worklist_reads import (  # noqa: F401 - fixture
    _child_script,
    _fresh_memo,
    _observations,
)


def _captured(contract: Any, trees: Any) -> tuple[CandidateTrees, CapturedBase]:
    return (
        CandidateTrees(trees.record.code_candidate.tree, trees.record.memory_candidate.tree),
        CapturedBase(
            trees.record.code_base.commit, trees.record.memory_base.commit, trees.before.wire.tree
        ),
    )


def test_real_child_parity_source_reads_and_held_conversion_at_two_result_sizes(
    world: World,  # noqa: F811
) -> None:
    files = _unconverted_base(world)
    files["onboarding/pkg/overview.md"] = b"# The governing package route\n"
    ports = _ports(world)
    replies: list[dict[str, Any]] = []
    observed = observe_child(replies, process_owner._reply)

    with mock.patch.object(review_tree_comparison, "converted_base_files", return_value=files):
        for size in (1, 180):
            for number in range(size):
                (world.code_worktree / "pkg" / f"extra-{number:03}.py").write_text("VALUE = 1\n")
            contract, trees = _live(world)
            candidate, _base = _captured(contract, trees)
            # The old computation consumes full converted files. Comparing against the held
            # branch itself masked a dropped Markdown/route-coverage regression in L42 attempt 1.
            with (
                recorded_reads() as baseline_reads,
                mock.patch.object(worklist_leaf, "converted_base_files", return_value=files),
                mock.patch.object(onboarding_trace, "converted_base_files", return_value=files),
            ):
                baseline = leaf_worklist(contract, persist=False, candidate=candidate)
            assert baseline is not None and baseline["state"] == "complete"
            changed = [
                item
                for item in baseline["items"]
                if item["kind"] == "unexplained_hunk" and "extra-" in item["subject"]
            ]
            assert changed and all(item["facts"]["coverage"]["route"] == "pkg" for item in changed)

            with mock.patch.object(
                review_tree_knowledge, "isolated_leaf_worklist", direct_leaf_view
            ):
                baseline_public = ports.trees(_query())
            review_leaf_view_memo.LEAF_VIEW_MEMO.clear()
            with mock.patch.object(process_owner, "_reply", observed), recorded_reads() as imported:
                answer = ports.trees(_query())
            assert answer.state == "trees" and answer.worklist is not None and answer.worklist.bound
            child = replies[-1]
            core = child["document"]
            assert core == baseline and child["reads"] == baseline_reads
            assert json.dumps(core) == json.dumps(baseline)
            assert _body(answer, by_alias=True) == _body(baseline_public, by_alias=True)
            assert child["pid"] != os.getpid()
            assert child["source"]["pythonExecutable"] == Path(sys.executable).resolve().as_posix()
            assert child["module"] == str(
                Path(child["source"]["packageRoot"]) / "application/reviewer_worklist_child.py"
            )
            assert all(imported[path] == identity for path, identity in child["reads"].items())
            assert child["request_payload"]["base"]["read_tree"] == trees.before.wire.tree
            assert child["request_payload"]["candidate"] == {
                "code": candidate.code,
                "memory": candidate.memory,
            }
            print(
                json.dumps(
                    {
                        "size": size,
                        "protocol_bytes": child["bytes"],
                        "read_manifest_bytes": len(json.dumps(child["reads"]).encode()),
                        "child_pid": child["pid"],
                        "source": child["source"],
                        "module": child["module"],
                    },
                    sort_keys=True,
                )
            )
            count = len(replies)
            assert _body(ports.trees(_query()), by_alias=True) == _body(answer, by_alias=True)
            assert len(replies) == count
        assert replies[-1]["bytes"] > 65536 and replies[-1]["bytes"] > replies[0]["bytes"]

        # The same real child entry fails loudly if it tries a second capture, base lookup or
        # conversion. Only the test launcher inserts these sentinels into that child process.
        guarded = """
from agents_remember.application import reviewer_worklist_child as child
from agents_remember.application.knowledge_worklist import leaf, onboarding_trace
def forbidden(*args, **kwargs):
    raise AssertionError('second capture, base lookup or conversion')
leaf.recorded_memory_base = forbidden
leaf._captured_code = forbidden
leaf.directory_snapshot = forbidden
leaf.converted_base_files = forbidden
onboarding_trace.converted_base_files = forbidden
child.main()
"""
        review_leaf_view_memo.LEAF_VIEW_MEMO.clear()
        with _child_script(guarded):
            guarded_answer = ports.trees(_query())
        assert _body(guarded_answer, by_alias=True) == _body(answer, by_alias=True)


def test_real_child_transport_failures_are_explicit_uncached_and_recoverable(world: World) -> None:  # noqa: F811
    world.edit()
    ports = _ports(world)
    cases = (
        "sys.stdout.write('{')",
        "sys.exit(7)",
        "answer['request'] = 'other'; print(json.dumps(answer), flush=True)",
        "answer['source'] = {**answer['source'], 'sourceDigest': 'other'}; print(json.dumps(answer), flush=True)",
        "answer['module'] = '/another/package.py'; print(json.dumps(answer), flush=True)",
        "answer['reads'] = {'/missing': 'bad identity'}; print(json.dumps(answer), flush=True)",
        "answer['reads'] = {'resolve:relative': 'resolved:/target'}; print(json.dumps(answer), flush=True)",
        "answer['reads'] = {'resolve:/locator': 'sha256:' + '0' * 64}; print(json.dumps(answer), flush=True)",
        "answer['reads'] = {'exists:/locator': 'resolved:/target'}; print(json.dumps(answer), flush=True)",
        "answer['reads'] = {'resolve:/locator': 'resolved:relative'}; print(json.dumps(answer), flush=True)",
        "answer['reads'] = {'resolve:/locator': 'resolved:/bad\\0path'}; print(json.dumps(answer), flush=True)",
        "answer['document'] = {'schema': 'knowledge-worklist/v1', 'state': 'complete', 'pairing': {}, 'items': [], 'incomplete': []}; print(json.dumps(answer), flush=True)",
        "sys.stderr.write('x' * 262144); sys.stdout.write('invalid JSON')",
        "answer['document'] = {'schema': 'knowledge-worklist/v1', 'state': 'incomplete', 'pairing': {}, 'items': [], 'incomplete': [{'input': 'run', 'detail': float('nan')}]}; print(json.dumps(answer), flush=True)",
    )
    for fault in cases:
        with _child_script(_REPLY + fault) as children:
            answer = ports.trees(_query())
        assert answer.state == "refused" and answer.refusal is not None, fault
        assert "worklist" in answer.refusal.detail and answer.refusal.next_action
        assert len(review_leaf_view_memo.LEAF_VIEW_MEMO) == 0
        assert all(child.poll() is not None for child in children)
    app = FastAPI()
    answers: list[Any] = []

    def routed(query: Any) -> Any:
        value = ports.trees(query)
        answers.append(value)
        return value

    register_review_trees_route(app, routed)
    client = TestClient(app)
    for number, valid in (
        ("1e400", False),
        ("-1e400", False),
        ("1e308", True),
        ("-1e308", True),
        ("-1e-400", True),
    ):
        script = f"""
import json, sys
from agents_remember.application import reviewer_worklist_child as child
answer = child._run(json.loads(sys.stdin.readline()))
answer['document']['items'][0]['facts']['numeric_control'] = 'NUMBER'
print(json.dumps(answer).replace('"NUMBER"', {number!r}), flush=True)
"""
        review_leaf_view_memo.LEAF_VIEW_MEMO.clear()
        with _child_script(script) as children:
            response = client.get(
                "/api/review/trees", params={"repo": REPO, "master": MASTER, "leaf": LEAF}
            )
        answer = answers[-1]
        assert response.status_code == 200
        public = response.json()
        if not valid:
            assert answer.state == "refused" and answer.refusal is not None, number
            assert "malformed" in answer.refusal.detail and answer.refusal.next_action
            assert len(review_leaf_view_memo.LEAF_VIEW_MEMO) == 0
            assert public["state"] == "refused" and "worklist" not in public
        else:
            assert answer.state == "trees" and answer.worklist is not None
            value = answer.worklist.items[0]["facts"]["numeric_control"]
            assert value == float(number)
            serialized = public["worklist"]["items"][0]["facts"]["numeric_control"]
            assert serialized == value and math.copysign(1, serialized) == math.copysign(1, value)
            assert len(review_leaf_view_memo.LEAF_VIEW_MEMO) == 1
        assert all(child.poll() is not None for child in children)
        print(
            json.dumps(
                {
                    "numeric_token": number,
                    "public": public,
                    "memo_entries": len(review_leaf_view_memo.LEAF_VIEW_MEMO),
                    "child_pids": [child.pid for child in children],
                }
            )
        )
    review_leaf_view_memo.LEAF_VIEW_MEMO.clear()
    contract, trees = _live(world)
    actual = subprocess.Popen

    def unavailable(argv: list[str], *args: Any, **kwargs: Any) -> Any:
        if argv[1:] == ["-P", "-m", process_owner.CHILD_MODULE]:
            raise FileNotFoundError("launch unavailable")
        return actual(argv, *args, **kwargs)

    with mock.patch.object(subprocess, "Popen", unavailable):
        refused = review_tree_knowledge._leaf_wide_parts(contract, trees)
    assert getattr(refused, "code", None) == "candidate_unresolved"
    assert len(review_leaf_view_memo.LEAF_VIEW_MEMO) == 0
    assert ports.trees(_query()).state == "trees"


def test_actual_disconnect_deadline_shutdown_and_queue_reap_children(world: World) -> None:  # noqa: F811
    world.edit()
    ports = _ports(world)
    assert ports.trees is not None
    contract, trees = _live(world)
    candidate, base = _captured(contract, trees)

    for stop in ("disconnect", "shutdown"):
        _route_stop(world, stop)

    owner = process_owner.ReviewerWorklistProcesses()
    collect = owner._collect
    with controlled_worklist_clock(process_owner) as clock:

        def expired_after_launch(*args: Any) -> Any:
            clock[0] += process_owner.DEADLINE_SECONDS + 1
            return collect(*args)

        with (
            _child_script("import threading; threading.Event().wait()") as expired_children,
            mock.patch.object(owner, "_collect", expired_after_launch),
            pytest.raises(process_owner.WorklistProcessError, match="deadline"),
        ):
            isolated_leaf_worklist(contract, candidate=candidate, base=base, processes=owner)
    assert len(expired_children) == 1 and expired_children[0].poll() is not None
    assert not owner._active

    # Two different computations hold both slots; a third waits its turn instead of being refused,
    # and a shutdown ends all three (MIK-R42 ruling 1).
    owner = process_owner.ReviewerWorklistProcesses()
    failures: list[Exception] = []

    def work(number: int) -> None:
        distinct = replace(candidate, memory=f"{candidate.memory[:-1]}{number:x}")
        try:
            isolated_leaf_worklist(contract, candidate=distinct, base=base, processes=owner)
        except Exception as error:
            failures.append(error)

    with _child_script("import threading; threading.Event().wait()") as children:
        workers = [threading.Thread(target=work, args=(number,)) for number in range(3)]
        for worker in workers:
            worker.start()
        wait_until(
            lambda: owner._waiting == 3 and len(owner._queue) == 1 and len(children) == 2,
            "third request queued behind both occupied child slots",
        )
        assert owner._waiting == 3 and len(children) == 2 and not failures
        owner.shutdown()
        for worker in workers:
            worker.join(timeout=HANG_GUARD_SECONDS)
    assert len(failures) == 3 and not owner._active and not owner._queue
    assert all(child.poll() is not None for child in children)


def _route_stop(world: World, stop: str) -> None:  # noqa: F811
    owner = process_owner.ReviewerWorklistProcesses()
    git_pids: list[int] = []
    with _child_script(_BLOCKED_GIT) as children:

        def read(query: Any) -> Any:
            return review_tree_knowledge.read_review_trees(world.config, query, processes=owner)

        async def received() -> dict[str, Any]:
            if children:
                git_pids[:] = _children(children[0].pid)
            if git_pids:
                if stop == "shutdown":
                    owner.shutdown()
                return {"type": "http.disconnect"}
            await asyncio.sleep(0)
            return {"type": "http.request", "body": b""}

        sent: list[dict[str, Any]] = []

        async def send(message: Any) -> None:
            sent.append(message)

        app = FastAPI()
        register_review_trees_route(app, read)
        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/review/trees",
            "raw_path": b"/api/review/trees",
            "query_string": f"repo={REPO}&master={MASTER}&leaf={LEAF}".encode(),
            "headers": [],
            "server": ("localhost", 1),
            "client": ("localhost", 2),
        }
        asyncio.run(asyncio.wait_for(app(scope, received, send), timeout=HANG_GUARD_SECONDS))
    assert git_pids and children and all(child.poll() is not None for child in children)
    assert all(not Path(f"/proc/{pid}").exists() for pid in git_pids)
    assert not owner._active and len(review_leaf_view_memo.LEAF_VIEW_MEMO) == 0


# -- MIK-R42 round 3: admission, sharing, lifetime, build mismatch, configuration independence -----


def _source() -> dict[str, Any]:
    return process_owner.build_identity(
        process_serving_build().payload().model_dump(mode="json", exclude_none=True)
    )


def _ask(owner: Any, payload: dict[str, Any], answers: list[Any], errors: list[Any]) -> None:
    try:
        answers.append(owner.compute(payload, _source()))
    except (Exception, ReadCancelled) as error:
        errors.append(error)


def test_identical_requests_share_one_child_and_others_wait_for_one_of_two_slots() -> None:
    _source()  # Resolve the build once before concurrent requesters use it.
    owner = process_owner.ReviewerWorklistProcesses()
    same: list[Any] = []
    other: list[Any] = []
    errors: list[Exception] = []
    with held_child_script(_child_script, _REPLY, "print(json.dumps(answer), flush=True)") as (
        children,
        release,
    ):
        threads = [
            threading.Thread(target=_ask, args=(owner, {"tree": "a"}, same, errors))
            for _ in range(4)
        ] + [
            threading.Thread(target=_ask, args=(owner, {"tree": name}, other, errors))
            for name in ("b", "c", "d")
        ]
        for thread in threads:
            thread.start()
        wait_until(
            lambda: owner._waiting == 7 and len(owner._queue) == 2 and _alive(children) == 2,
            "all seven requests admitted with two occupied slots",
        )
        most = _alive(children)
        release()
        most = max(most, joined_requesters(threads, children))
    assert not errors
    assert len(same) == 4 and all(answer == same[0] for answer in same)  # one answer, four copies
    assert len({id(answer) for answer in same}) == 4 and len(other) == 3
    assert len(children) == 4 and most == 2  # one shared child, three more, never over two at once
    assert not owner._active and not owner._flights and not owner._queue and owner._waiting == 0


def test_overload_is_refused_only_past_the_waiting_bound_or_the_deadline_and_says_so() -> None:
    _source()  # Resolve the build once before concurrent requesters use it.
    owner = process_owner.ReviewerWorklistProcesses()
    answers: list[Any] = []
    errors: list[Exception] = []
    with (
        _child_script("import threading; threading.Event().wait()") as children,
        mock.patch.object(process_owner, "MAX_WAITING_COMPUTATIONS", 4),
        controlled_worklist_clock(process_owner) as clock,
    ):
        threads = [
            threading.Thread(target=_ask, args=(owner, {"tree": number}, answers, errors))
            for number in range(4)
        ]
        for thread in threads:
            thread.start()
        wait_until(
            lambda: owner._waiting == 4 and len(owner._queue) == 2 and _alive(children) == 2,
            "four admitted computations with two children and two queued",
        )
        with pytest.raises(process_owner.WorklistOverloaded) as beyond:
            owner.compute({"tree": "fifth"}, _source())
        assert owner._waiting == 4 and len(owner._queue) == 2  # refused without joining the queue
        clock[0] += process_owner.DEADLINE_SECONDS + 1
        for thread in threads:
            thread.join(timeout=HANG_GUARD_SECONDS)
    assert beyond.value.code == "reviewer_busy"
    assert beyond.value.next_action == "the reviewer is computing other worklists; retry"
    # Two held the children and ran out of time; two never got a child, which is overload.
    kinds = sorted(type(error).__name__ for error in errors)
    assert kinds == ["WorklistOverloaded"] * 2 + ["WorklistProcessError"] * 2
    assert len(children) == 2 and _alive(children) == 0 and not answers
    assert not owner._active and owner._waiting == 0


def test_a_cancelled_requester_leaves_the_shared_child_to_the_others_and_the_last_reaps_it() -> (
    None
):
    """A requester that leaves never takes an answer; a stale build waits for its child instead."""
    owner = process_owner.ReviewerWorklistProcesses()
    answers: list[Any] = []
    errors: list[BaseException] = []
    leaving = threading.Event()

    def impatient() -> None:
        with process_owner.worklist_request(leaving):
            _ask(owner, {"tree": "a"}, [], errors)

    with held_child_script(_child_script, _REPLY, "print(json.dumps(answer), flush=True)") as (
        children,
        release,
    ):
        first = threading.Thread(target=impatient)
        second = threading.Thread(target=_ask, args=(owner, {"tree": "a"}, answers, errors))
        first.start()
        second.start()
        wait_until(
            lambda: owner._waiting == 2 and len(children) == 1, "both requesters sharing the child"
        )
        leaving.set()
        first.join(timeout=HANG_GUARD_SECONDS)
        assert not first.is_alive() and len(owner._active) == 1
        release()
        second.join(timeout=HANG_GUARD_SECONDS)
    assert len(answers) == 1 and len(children) == 1  # the other requester still got its answer
    # The requester that left is told it was cancelled, never a worklist failure (D569 mean 4).
    assert [type(error) for error in errors] == [ReadCancelled]

    sole = threading.Event()
    with _child_script("import threading; threading.Event().wait()") as children:
        errors.clear()

        def alone() -> None:
            with process_owner.worklist_request(sole):
                _ask(owner, {"tree": "b"}, [], errors)

        thread = threading.Thread(target=alone)
        thread.start()
        wait_until(lambda: bool(children), "worklist child started")
        sole.set()
        thread.join(timeout=HANG_GUARD_SECONDS)
        assert children and children[0].poll() is not None  # reaped before the request returned
    assert not owner._active

    _a_superseded_build_waits_for_its_child(owner)


def _a_superseded_build_waits_for_its_child(owner: Any) -> None:
    """A superseded build is stale (D569): it waits for its child, which lands instead of being
    killed; only a stopped build reaps it."""
    answers: list[Any] = []
    errors: list[BaseException] = []
    stale = BuildToken()

    def building(token: BuildToken, answered: list[Any]) -> None:
        with cancellable_read(token):
            _ask(owner, {"tree": "a"}, answered, errors)

    with held_child_script(_child_script, _REPLY, "print(json.dumps(answer), flush=True)") as (
        children,
        release,
    ):
        thread = threading.Thread(target=building, args=(stale, answers))
        thread.start()
        wait_until(lambda: owner._waiting == 1 and len(children) == 1, "the build's child")
        stale.mark_stale()  # a newer change superseded the build while its child computes
        # load-independent: under load this can only pass falsely, never fail falsely
        thread.join(timeout=0.3)
        assert thread.is_alive(), "the stale build left its child"
        release()
        thread.join(timeout=HANG_GUARD_SECONDS)
    # The child's answer reached the stale build: the child landed instead of being killed.
    assert len(answers) == 1 and not errors and len(children) == 1

    stopped = BuildToken()
    with _child_script("import threading; threading.Event().wait()") as children:
        thread = threading.Thread(target=building, args=(stopped, []))
        thread.start()
        wait_until(lambda: bool(children), "the stopped build's child")
        stopped.mark_stale()
        stopped.stop()  # the dashboard shuts down
        thread.join(timeout=HANG_GUARD_SECONDS)
        assert children[0].poll() is not None  # reaped before the build returned
    assert [type(error) for error in errors] == [ReadCancelled]
    assert not owner._active


def test_build_mismatch_asks_for_a_dashboard_restart(world: World) -> None:  # noqa: F811
    world.edit()
    ports = _ports(world)
    for script in (
        f"import sys; sys.exit({process_owner.EXIT_BUILD_MISMATCH})",
        _REPLY + "answer['source'] = {**answer['source'], 'sourceDigest': 'other'}; "
        "print(json.dumps(answer), flush=True)",
    ):
        with _child_script(script):
            answer = ports.trees(_query())
        assert answer.state == "refused" and answer.refusal is not None
        assert answer.refusal.code == "candidate_unresolved"
        assert "restart the dashboard" in answer.refusal.next_action
        assert "installed package changed" in answer.refusal.detail
    assert len(review_leaf_view_memo.LEAF_VIEW_MEMO) == 0


def test_overload_is_its_own_refusal_code_with_a_true_action(world: World) -> None:  # noqa: F811
    world.edit()
    contract, trees = _live(world)
    overloaded = process_owner.WorklistOverloaded("queue full")
    with mock.patch.object(review_tree_knowledge, "isolated_leaf_worklist", side_effect=overloaded):
        refusal = review_tree_knowledge._leaf_wide_parts(contract, trees)
    assert getattr(refusal, "code", None) == "reviewer_busy"
    assert getattr(refusal, "next_action", "") == "the reviewer is computing other worklists; retry"
    assert len(review_leaf_view_memo.LEAF_VIEW_MEMO) == 0


def test_four_concurrent_first_reads_answer_alike_from_one_child(world: World) -> None:  # noqa: F811
    """The pin race (MIK-R42 ruling 5) and the shared child (ruling 1) on a fresh comparison."""

    world.edit()
    ports = _ports(world)
    answers: list[Any] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(4)

    def first_read() -> None:
        barrier.wait(timeout=HANG_GUARD_SECONDS)
        try:
            answers.append(ports.trees(_query()))
        except Exception as error:
            errors.append(error)

    with _observations() as replies:
        threads = [threading.Thread(target=first_read) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
    assert not errors and len(answers) == 4
    assert [answer.state for answer in answers] == ["trees"] * 4, [
        getattr(answer.refusal, "detail", None) for answer in answers
    ]
    assert len({_body(answer, by_alias=True) for answer in answers}) == 1
    assert len(replies) == 1  # one child answered all four


def test_three_changed_leaves_opened_in_quick_succession_all_answer(world: World) -> None:  # noqa: F811
    owner = process_owner.ReviewerWorklistProcesses()
    answers: list[Any] = []
    delayed = (
        "from agents_remember.application import reviewer_worklist_child as child\nchild.main()"
    )

    def read() -> None:
        answers.append(
            review_tree_knowledge.read_review_trees(world.config, _query(), processes=owner)
        )

    world.edit()
    with held_child_script(_child_script, "", delayed) as (children, release):
        threads = []
        for number in range(3):
            (world.code_worktree / CODE_FILE).write_text(
                CODE_V1.replace("return value", f"return value + {number}"), encoding="utf-8"
            )
            threads.append(threading.Thread(target=read))
            threads[-1].start()
            wait_until(
                lambda number=number: owner._waiting == number + 1, "changed leaf request admitted"
            )
        wait_until(
            lambda: len(owner._queue) == 1 and _alive(children) == 2,
            "third leaf queued behind two children",
        )
        most = _alive(children)
        release()
        most = max(most, joined_requesters(threads, children))
    assert [answer.state for answer in answers] == ["trees"] * 3
    assert all(answer.worklist is not None for answer in answers)
    assert len(children) == 3 and most == 2
    assert not owner._active and owner._waiting == 0


linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="parent-death signal")


@linux_only
def test_the_child_and_its_git_children_end_at_its_own_deadline(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    environment = process_owner._environment(_source())
    child = subprocess.Popen(
        [sys.executable, "-P", "-c", _LIFETIME_CHILD, "0.8", str(tmp_path)],
        env=environment,
        start_new_session=True,
        stdin=subprocess.PIPE,
    )
    until = time.monotonic() + HANG_GUARD_SECONDS
    git: list[int] = []
    while not git and time.monotonic() < until:
        git = _children(child.pid)
        time.sleep(0.05)
    assert git, "the child never started its Git process"
    assert child.stdin is not None
    child.stdin.write(b"x")
    child.stdin.close()  # The alarm starts only after its Git descendant was observed.
    assert _wait_gone([child.pid, *git], HANG_GUARD_SECONDS)
    assert child.wait(timeout=HANG_GUARD_SECONDS) < 0  # killed, not exited


@linux_only
def test_a_killed_dashboard_takes_the_child_blocked_in_git_and_its_git_process_with_it(
    world: World,  # noqa: F811
    tmp_path: Path,
) -> None:
    world.edit()
    contract, trees = _live(world)
    candidate, base = _captured(contract, trees)
    payload = json.loads(
        json.dumps(
            {
                "contract": asdict(contract),
                "candidate": asdict(candidate),
                "base": asdict(base),
            },
            default=lambda value: value.as_posix(),
        )
    )
    spec = tmp_path / "spec.json"
    spec.write_text(
        json.dumps({"payload": payload, "source": _source(), "script": _BLOCKED_GIT}),
        encoding="utf-8",
    )
    environment = process_owner._environment(_source())
    parent = subprocess.Popen(
        [sys.executable, "-P", "-c", _PARENT, str(spec)],
        env=environment,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert parent.stdout is not None and parent.stdout.readline().strip() == "ready"
        until = time.monotonic() + 30
        child: list[int] = []
        git: list[int] = []
        while not git and time.monotonic() < until:
            child = _all_children(parent.pid)
            git = _children(child[0]) if child else []
            time.sleep(0.05)
        assert child and git, "the child never blocked in Git"
        parent.kill()  # SIGKILL: no handler, no shutdown, no cleanup of any kind runs
        parent.wait(timeout=HANG_GUARD_SECONDS)
        assert _wait_gone([*child, *git], HANG_GUARD_SECONDS), (child, git)
    finally:
        parent.kill()
        parent.wait(timeout=HANG_GUARD_SECONDS)
        if parent.stdout is not None:
            parent.stdout.close()


_HOSTILE_GIT_CONFIG = """\
[diff]
    noprefix = true
    mnemonicPrefix = true
    srcPrefix = SRC/
    dstPrefix = DST/
    external = /bin/false
    renames = copies
    colorMoved = zebra
[color]
    ui = always
[core]
    quotePath = false
"""


def test_the_reviewers_diff_reads_do_not_depend_on_the_users_git_configuration(
    world: World,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prefix, mnemonic, external-driver and forced-colour settings change no answer (MIK-R42)."""

    world.edit()
    (world.code_worktree / "pkg" / "renamed.py").write_text("RENAMED = 1\n")
    ports = _ports(world)
    clean = tmp_path / "clean.gitconfig"
    clean.write_text("", encoding="utf-8")
    hostile = tmp_path / "hostile.gitconfig"
    hostile.write_text(_HOSTILE_GIT_CONFIG, encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    bodies: dict[str, tuple[bytes, bytes]] = {}
    for name, config in (("clean", clean), ("hostile", hostile)):
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
        review_leaf_view_memo.LEAF_VIEW_MEMO.clear()
        trees = ports.trees(_query())
        assert trees.state == "trees" and trees.worklist is not None, name
        assert "knowledge_diff" not in trees.model_dump(by_alias=True)
        review = ports.review(world.review())
        bodies[name] = (_body(trees, by_alias=True), _body(review))
    assert bodies["hostile"] == bodies["clean"]


def test_every_parsed_diff_names_its_own_prefix_colour_and_driver() -> None:
    assert set(PARSED_DIFF_OPTIONS) <= set(review_source_inventory._RAW_ARGS)
    assert set(DIFF_PREFIX_OPTIONS) <= set(code.BLOB_DIFF_ARGS)
    assert {"--no-color", "--no-ext-diff"} <= set(code.BLOB_DIFF_ARGS)


def test_each_published_diff_command_is_the_argument_list_its_measurement_executes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A published command text is ``git`` plus exactly the arguments its call ran (MIK-R42)."""

    before = TreeSide(tree_id="a" * 40, root="/scratch/before")
    after = TreeSide(tree_id="b" * 40, root="/scratch/after")
    executed: list[tuple[Path, list[str]]] = []

    def observed(root: Path, args: list[str], *_options: Any) -> subprocess.CompletedProcess[str]:
        executed.append((root, list(args)))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(review_rename_inference, "run_git", observed)
    monkeypatch.setattr(review_source_inventory, "run_git", observed)
    assert review_rename_inference.git_rename_inference(before, after).available
    inventory = review_source_inventory.review_inventory(before, after)
    assert inventory.state == "measured"
    (_, rename_args), (raw_root, raw_args) = executed
    sources = review_rename_inference.RenameInferenceSources(before_code=before, after_code=after)
    assert review_rename_inference.rename_command(sources) == " ".join(("git", *rename_args))
    assert inventory.command == " ".join(("git", "-C", str(raw_root), *raw_args))
    expansion = TREE_DIFF_COMMAND.format(before_tree=before.tree_id, after_tree=after.tree_id)
    assert expansion == " ".join(("git", *raw_args))
    # One child now measures the raw change records and the numstat line counts together:
    # the executed call carries both halves' flags, and the published command matches it.
    assert set(review_source_inventory._RAW_ARGS) == set(raw_args) - {before.tree_id, after.tree_id}
    assert "--raw" in raw_args and "--numstat" in raw_args
    for args in (rename_args, raw_args):
        assert set(PARSED_DIFF_OPTIONS) <= set(args)


def test_a_busy_default_executor_cannot_delay_a_tree_read() -> None:
    """The route's blocking reads run on their own threads, not the loop's shared executor."""

    def port(query: Any) -> Any:
        return ReviewTreesResult(
            state="not-converted",
            repository_id=query.repository_id,
            master=query.master,
            leaf_id=query.leaf_id,
        )

    app = FastAPI()
    register_review_trees_route(app, port)

    async def scenario() -> None:
        async with busy_default_executor() as background:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://reviewer"
            ) as client:
                response = await asyncio.wait_for(
                    client.get(
                        "/api/review/trees", params={"repo": REPO, "master": MASTER, "leaf": LEAF}
                    ),
                    timeout=HANG_GUARD_SECONDS,
                )
            assert response.status_code == 200 and response.json()["state"] == "not-converted"
            assert all(not job.done() for job in background)

    asyncio.run(scenario())


def test_a_pin_another_reader_made_or_is_making_is_the_answer_not_a_refusal(
    world: World,  # noqa: F811
) -> None:
    """MIK-R42 ruling 5: creating the pin is idempotent and a held ref lock is waited out."""

    world.edit()
    _contract, trees = _live(world)
    ref = trees.record.code_candidate.ref
    assert ref is not None
    # One side suffices: the code candidate's pin, in the code repository.
    record = trees.record.model_copy(
        update={"memory_candidate": trees.record.memory_candidate.model_copy(update={"ref": None})}
    )
    repository, tree = Path(record.code_candidate.repository), record.code_candidate.tree

    def git_in(*argv: str, check: bool = True) -> str:
        done = subprocess.run(
            ["git", *argv], cwd=repository, capture_output=True, text=True, check=check
        )
        return done.stdout.strip()

    git_in("update-ref", "-d", ref)
    actual = review_tree_comparison.run_git
    losing = [True]

    def racing(root: Path, argv: list[str], *args: Any) -> Any:
        if argv[:2] == ["update-ref", ref] and losing:
            losing.clear()
            actual(root, ["update-ref", ref, tree])  # another reader creates the very same pin
            return subprocess.CompletedProcess(
                argv, 128, "", f"fatal: cannot lock ref '{ref}': reference already exists"
            )
        return actual(root, argv, *args)

    with mock.patch.object(review_tree_comparison, "run_git", racing):
        assert review_tree_comparison._pin(record) is None
    assert git_in("rev-parse", ref) == tree  # kept, and not rolled back as if it were this one's

    git_in("update-ref", "-d", ref)
    attempts = []

    def last_race(root: Path, argv: list[str], *args: Any) -> Any:
        if argv[:2] == ["update-ref", ref]:
            attempts.append(argv)
            if len(attempts) == review_tree_comparison._PIN_ATTEMPTS:
                actual(root, ["update-ref", ref, tree])
            return subprocess.CompletedProcess(argv, 128, "", "cannot lock ref")
        return actual(root, argv, *args)

    with mock.patch.object(review_tree_comparison, "run_git", last_race):
        assert review_tree_comparison._pin(record) is None
    assert len(attempts) == 5 and git_in("rev-parse", ref) == tree

    # A ref naming another tree is never moved: that is still a refusal.
    git_in("update-ref", ref, record.code_base.tree or "", tree)
    refusal = review_tree_comparison._pin(record)
    assert refusal is not None and "already names" in refusal.detail
    assert git_in("rev-parse", ref) == record.code_base.tree

    # A lock another reader holds for a moment is waited out.
    git_in("update-ref", "-d", ref)
    lock = Path(git_in("rev-parse", "--path-format=absolute", "--git-path", ref) + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("")
    blocked_attempts: list[Any] = []

    def held_lock(root: Path, argv: list[str], *args: Any) -> Any:
        result = actual(root, argv, *args)
        if argv[:2] == ["update-ref", ref] and lock.exists():
            assert result.returncode != 0 and "cannot lock ref" in result.stderr
            blocked_attempts.append(result)
            lock.unlink()  # Only after the contender actually encountered the held ref lock.
        return result

    with mock.patch.object(review_tree_comparison, "run_git", held_lock):
        assert review_tree_comparison._pin(record) is None
    assert len(blocked_attempts) == 1
    assert git_in("rev-parse", ref) == tree and not lock.exists()


# -- MIK-R42 round 4: joining a cancelled flight, the sharing bound, one deadline per request -----


def test_a_request_arriving_while_a_cancelled_flight_is_reaped_starts_its_own_computation() -> None:
    owner = process_owner.ReviewerWorklistProcesses()
    answers: list[Any] = []
    errors: list[BaseException] = []
    leaving = threading.Event()

    def impatient() -> None:
        with process_owner.worklist_request(leaving):
            _ask(owner, {"tree": "a"}, [], errors)

    with held_child_script(_child_script, _REPLY, "print(json.dumps(answer), flush=True)") as (
        children,
        release,
    ):
        first = threading.Thread(target=impatient)
        first.start()
        wait_until(lambda: bool(children), "worklist child started")
        # Hold the first flight in its reaping: cancelled, child still alive, still registered.
        real_stop = process_owner._stop
        reaping = threading.Event()

        def slow_stop(process: Any) -> None:
            assert reaping.wait(HANG_GUARD_SECONDS), "reaping was not released"
            real_stop(process)

        with mock.patch.object(process_owner, "_stop", slow_stop):
            leaving.set()

            def cancelled() -> bool:
                with owner._lock:
                    return any(f.cancel.is_set() for f in owner._flights.values())

            wait_until(cancelled, "the first flight cancelled before reaping")
            second = threading.Thread(target=_ask, args=(owner, {"tree": "a"}, answers, errors))
            second.start()
            wait_until(
                lambda: len(children) == 2,
                "new request started its own child while first is reaping",
            )
            release()
            reaping.set()
            first.join(timeout=HANG_GUARD_SECONDS)
            second.join(timeout=HANG_GUARD_SECONDS)
    assert len(answers) == 1, errors  # the newcomer was answered, not told "cancelled"
    assert [type(error) for error in errors] == [ReadCancelled]  # only the one that left
    assert len(children) == 2 and not owner._active and not owner._flights


def test_twelve_identical_concurrent_reads_share_one_child_without_a_refusal() -> None:
    _source()  # Resolve the build once before concurrent requesters use it.
    owner = process_owner.ReviewerWorklistProcesses()
    answers: list[Any] = []
    errors: list[Exception] = []
    with held_child_script(_child_script, _REPLY, "print(json.dumps(answer), flush=True)") as (
        children,
        release,
    ):
        threads = [
            threading.Thread(target=_ask, args=(owner, {"tree": "same"}, answers, errors))
            for _ in range(12)
        ]
        for thread in threads:
            thread.start()
        wait_until(
            lambda: owner._waiting == 12 and len(children) == 1, "all twelve sharers admitted"
        )
        release()
        for thread in threads:
            thread.join(timeout=HANG_GUARD_SECONDS)
    assert not errors and len(answers) == 12 and len(children) == 1
    assert all(answer == answers[0] for answer in answers)


def test_the_requests_deadline_runs_from_its_arrival_and_the_child_gets_what_is_left(
    world: World,  # noqa: F811
) -> None:
    world.edit()
    slow = review_tree_knowledge._worklist_view
    owner = process_owner.ReviewerWorklistProcesses()
    budgets: list[float] = []
    collect = owner._collect
    with controlled_worklist_clock(process_owner) as clock:
        arrived = clock[0]

        def slow_diff(*args: Any, **kwargs: Any) -> Any:
            clock[0] += 1.2  # work before the child consumes the injected request clock
            return slow(*args, **kwargs)

        def expire_with_remaining_budget(process: Any, data: bytes, flight: Any) -> Any:
            assert flight.created == arrived
            budgets.append(process_owner.DEADLINE_SECONDS - (clock[0] - flight.created))
            clock[0] = arrived + process_owner.DEADLINE_SECONDS + 1
            return collect(process, data, flight)

        with (
            _child_script("import threading; threading.Event().wait()") as children,
            mock.patch.object(process_owner, "DEADLINE_SECONDS", 2.0),
            mock.patch.object(review_tree_knowledge, "_worklist_view", slow_diff),
            mock.patch.object(owner, "_collect", expire_with_remaining_budget),
            process_owner.worklist_request(threading.Event()),
        ):
            answer = review_tree_knowledge.read_review_trees(
                world.config, _query(), processes=owner
            )
    assert answer.state == "refused" and answer.refusal is not None
    assert "deadline" in answer.refusal.detail
    assert budgets == pytest.approx([0.8])  # the child receives only what remains of the request
    assert len(children) == 1 and children[0].poll() is not None


def test_the_waiting_bound_counts_computations_not_the_requests_sharing_them() -> None:
    process_serving_build.cache_clear()
    identity_threads: list[int] = []
    resolve = build_info.resolve_serving_build

    def observed_build() -> Any:
        identity_threads.append(threading.get_ident())
        return resolve()

    with mock.patch.object(build_info, "resolve_serving_build", observed_build):
        _prove_computation_bound()
    assert identity_threads == [threading.get_ident()]


def _prove_computation_bound() -> None:
    _source()  # Resolve the build once on the caller thread, even when this node runs alone.
    assert process_owner.MAX_WAITING_COMPUTATIONS == 8
    assert process_owner.MAX_ACTIVE_CHILDREN == 2
    assert process_owner.DEADLINE_SECONDS == 60
    owner = process_owner.ReviewerWorklistProcesses()
    answers: list[Any] = []
    errors: list[Exception] = []
    release = threading.Event()
    collect = owner._collect
    threads: list[threading.Thread] = []

    def held(*args: Any) -> Any:
        assert release.wait(HANG_GUARD_SECONDS), (
            "requesters did not reach the controlled collection barrier"
        )
        return collect(*args)

    def joined(waiters: int, computations: int) -> None:
        def ready() -> bool:
            with owner._lock:
                return owner._waiting == waiters and len(owner._flights) == computations

        wait_until(
            ready, f"{waiters} requesters to join {computations} computations; errors={errors}"
        )

    with (
        _child_script(_REPLY + "print(json.dumps(answer), flush=True)") as children,
        mock.patch.object(owner, "_collect", held),
    ):
        try:
            # Sharers never use computation slots, including when the next distinct flight joins.
            threads = [
                threading.Thread(target=_ask, args=(owner, {"tree": 0}, answers, errors))
                for _ in range(12)
            ]
            for thread in threads:
                thread.start()
            joined(12, 1)
            more = [
                threading.Thread(target=_ask, args=(owner, {"tree": n}, answers, errors))
                for n in range(1, 8)
            ]
            threads.extend(more)
            for thread in more:
                thread.start()
            joined(19, 8)
            with pytest.raises(process_owner.WorklistOverloaded):
                owner.compute({"tree": "new"}, _source())
        finally:
            release.set()
            for thread in threads:
                thread.join(timeout=HANG_GUARD_SECONDS)
            owner.shutdown()
    assert not errors and len(answers) == 19
    assert len(children) == 8 and not owner._flights and not owner._active


def test_a_flight_thread_start_failure_is_a_refusal_and_the_next_read_recovers(
    world: World,  # noqa: F811
) -> None:
    world.edit()
    owner = process_owner.ReviewerWorklistProcesses()
    with mock.patch("agents_remember.cli.dashboard.ReviewerWorklistProcesses", return_value=owner):
        ports = _ports(world)
    with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("cannot start")):
        answer = ports.trees(_query())
    assert answer.state == "refused" and answer.refusal is not None
    assert answer.refusal.code == "candidate_unresolved"
    assert "thread could not start" in answer.refusal.detail
    assert not owner._flights and not owner._active and not owner._queue and owner._waiting == 0
    assert not review_leaf_view_memo.LEAF_VIEW_MEMO
    try:
        assert ports.trees(_query()).state == "trees"
    finally:
        owner.shutdown()


def test_an_already_exhausted_idle_request_names_its_lifetime_not_busy_computations() -> None:
    source = _source()
    owner = process_owner.ReviewerWorklistProcesses()
    arrival = process_owner._ARRIVAL.set(time.monotonic() - process_owner.DEADLINE_SECONDS - 1)
    try:
        with pytest.raises(process_owner.WorklistOverloaded) as failed:
            owner.compute({}, source)
        assert "request's lifetime" in str(failed.value) and "busy" not in str(failed.value)
        assert failed.value.code == "reviewer_busy"
        assert failed.value.next_action == "the reviewer is computing other worklists; retry"
        assert not owner._flights and not owner._active and not owner._queue and owner._waiting == 0
    finally:
        process_owner._ARRIVAL.reset(arrival)
        owner.shutdown()


@pytest.mark.parametrize("process_error", [True, False], ids=["process-error", "moved-inputs"])
def test_oversized_failure_text_stays_a_valid_bounded_refusal(
    world: World,  # noqa: F811
    process_error: bool,
) -> None:
    world.edit()
    contract, trees = _live(world)
    text = "source-error-or-path-" * PROSE_MAX_LENGTH
    with (
        mock.patch.object(review_tree_knowledge, "leaf_view_key", return_value=None),
        mock.patch.object(
            review_tree_knowledge,
            "_compute_leaf_parts",
            side_effect=process_owner.WorklistProcessError(text) if process_error else None,
            return_value=(None, False, {}),
        ),
        mock.patch.object(review_tree_knowledge, "moved_inputs", return_value=(text,)),
    ):
        result = review_tree_knowledge._leaf_wide_parts(contract, trees)
    assert isinstance(result, ReviewRefusal)
    assert result.code == ("candidate_unresolved" if process_error else "inputs_changing")
    assert result.detail and len(result.detail) == PROSE_MAX_LENGTH
    assert result.offending_input and len(result.offending_input) <= REFERENCE_MAX_LENGTH
    assert result.next_action
    assert not review_leaf_view_memo.LEAF_VIEW_MEMO


def test_the_blob_hunks_and_unique_binder_ignore_colour_and_ambient_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _repository(tmp_path / "code")
    lines = [f"VALUE_{n} = {n}\n" for n in range(20)]
    lines[0] = "def land(): return 1\n"
    before = commit(repository, {"pkg/added.py": "".join(lines)})
    lines[9], lines[12] = "VALUE_9 = 100\n", "VALUE_12 = 200\n"
    after = commit(repository, {"pkg/added.py": "".join(lines)})
    clean, hostile = tmp_path / "clean.gitconfig", tmp_path / "hostile.gitconfig"
    clean.write_text("")
    hostile.write_text("[color]\n ui = always\n[diff]\n interHunkContext = 5\n")
    readings = []
    for configuration, context in ((clean, ""), (hostile, ""), (clean, "-u5"), (hostile, "-u5")):
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(configuration))
        monkeypatch.setenv("GIT_DIFF_OPTS", context)
        trees = code.CodeTrees.open(repository, before, after)
        hunks = trees.hunks(trees.base()["pkg/added.py"], trees.candidate()["pkg/added.py"])
        assert hunks is not None and len(hunks) == 2
        assert [(h.old_count, h.new_count) for h in hunks] == [(1, 1), (1, 1)]
        assert trees.unique_binder("land") == "pkg/added.py"
        readings.append([h.to_document() for h in hunks])
    assert all(reading == readings[0] for reading in readings)
