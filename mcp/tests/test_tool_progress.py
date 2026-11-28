"""Progress bridge, heartbeat, phase timings, and the write-lock wait (DEP-R05b)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any

from agents_remember.application.tool_answer_log import (
    ToolCaller,
    ToolCallRecord,
    record_tool_call,
    tool_call_context,
)
from agents_remember.application.tool_progress import (
    CallProgress,
    bind_progress_sender,
    finish_phase,
    phase,
    report_tool_progress,
    reset_progress_sender,
)
from agents_remember.cli import role_launch_progress
from agents_remember.mcp.server import AgentsRememberMCP
from agents_remember.mcp.tool_progress import tool_progress_scope
from agents_remember.worktrees.modules.args import WorktreeArgs, report_operation_progress
from mcp.client.stdio import stdio_client
from mcp.types import ToolAnnotations
from test_worktree_sync import SyncFixture

from mcp import Client, ClientSession, StdioServerParameters
from mcp import types as mcp_types


class _ProgressRecorder:
    """Records every notification a client receives for one call."""

    def __init__(self) -> None:
        self.events: list[tuple[float, float | None, str | None]] = []

    async def __call__(self, progress: float, total: float | None, message: str | None) -> None:
        self.events.append((progress, total, message))

    @property
    def messages(self) -> list[str]:
        return [message for _progress, _total, message in self.events if message is not None]


class _FakeContext:
    """Stands in for the MCP Context of a request in reporter-level tests."""

    def __init__(self) -> None:
        self.calls: list[tuple[float, float | None, str | None]] = []

    async def report_progress(
        self, progress: float, total: float | None = None, message: str | None = None
    ) -> None:
        self.calls.append((progress, total, message))


def _phased_server() -> AgentsRememberMCP:
    server = AgentsRememberMCP("progress test")

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def phased() -> dict[str, Any]:
        with phase("alpha"):
            # load-independent: two phase notifications must be ordered, not timed
            await asyncio.sleep(0.01)
        with phase("beta"):
            # load-independent: two phase notifications must be ordered, not timed
            await asyncio.sleep(0.01)
        return {"ok": True}

    return server


def _wire_text(result: Any) -> str:
    return "".join(
        block.text for block in result.content if isinstance(block, mcp_types.TextContent)
    )


def test_a_phased_call_reports_monotonic_progress_outside_the_answer() -> None:
    async def exercise() -> tuple[Any, str, _ProgressRecorder]:
        recorder = _ProgressRecorder()
        async with Client(_phased_server()) as client:
            result = await client.call_tool("phased", {}, progress_callback=recorder)
            return result, _wire_text(result), recorder

    result, text, recorder = asyncio.run(exercise())

    assert result.is_error is False
    assert "phaseTimingsMs" not in text
    assert "phase: alpha" in recorder.messages
    assert "phase: beta" in recorder.messages
    counters = [progress for progress, _total, _message in recorder.events]
    assert counters == sorted(counters)
    assert len(set(counters)) == len(counters)


def test_a_failing_client_callback_never_aborts_the_call() -> None:
    async def broken(progress: float, total: float | None, message: str | None) -> None:
        raise RuntimeError("the harness refused the notification")

    async def exercise() -> Any:
        async with Client(_phased_server()) as client:
            return await client.call_tool("phased", {}, progress_callback=broken)

    result = asyncio.run(exercise())

    assert result.is_error is False
    assert json.loads(_wire_text(result)) == {"ok": True}


def test_a_failing_server_progress_delivery_never_aborts_the_call() -> None:
    """A transport error on the server side is contained; phases still record."""

    class _Failing:
        async def report_progress(
            self, progress: float, total: float | None = None, message: str | None = None
        ) -> None:
            del progress, total, message
            raise RuntimeError("the transport closed before the notification left")

    async def exercise() -> list[dict[str, Any]]:
        progress = CallProgress()
        async with tool_progress_scope(_Failing(), progress=progress, heartbeat_seconds=0.01):
            with tool_call_context("phased", {}, progress=progress):
                with phase("fragile"):
                    # load-independent: gives the failing consumer one delivery attempt before teardown
                    await asyncio.sleep(0.03)
        assert report_tool_progress("after teardown") is None
        return progress.timings()

    rows = asyncio.run(exercise())

    assert [row["phase"] for row in rows] == ["fragile"]


def test_cancelling_the_call_still_drains_the_reporter() -> None:
    """Cancellation cannot leave the heartbeat sending after the call returns."""

    async def exercise() -> tuple[int, int]:
        fake = _FakeContext()
        progress = CallProgress()
        started = asyncio.Event()

        async def body() -> None:
            async with tool_progress_scope(fake, progress=progress, heartbeat_seconds=0.01):
                with tool_call_context("phased", {}, progress=progress):
                    with phase("holding"):
                        started.set()
                        # load-independent: the test cancels this wait; it never elapses
                        await asyncio.sleep(10)

        task = asyncio.create_task(body())
        await started.wait()
        # load-independent: lets the heartbeat fire before cancellation
        await asyncio.sleep(0.03)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        before = len(fake.calls)
        report_tool_progress("after teardown")
        # load-independent: confirms no late send after teardown
        await asyncio.sleep(0.05)
        return before, len(fake.calls)

    before, after = asyncio.run(exercise())

    assert after == before


def test_the_scope_heartbeats_the_current_phase_and_unbinds_on_exit() -> None:
    async def exercise() -> tuple[list[tuple[float, float | None, str | None]], list[str]]:
        fake = _FakeContext()
        progress = CallProgress()
        async with tool_progress_scope(fake, progress=progress, heartbeat_seconds=0.02):
            with tool_call_context("phased", {}, progress=progress):
                with phase("holding"):
                    report_tool_progress("marker")
                    # load-independent: allows at least one heartbeat during the held phase
                    await asyncio.sleep(0.07)
        before = len(fake.calls)
        report_tool_progress("after teardown")
        # load-independent: confirms no send after teardown
        await asyncio.sleep(0.05)
        after = [message for _progress, _total, message in fake.calls[before:] if message]
        return fake.calls[:before], after

    during, after = asyncio.run(exercise())

    messages = [message for _progress, _total, message in during if message]
    assert "marker" in messages
    assert any(message.startswith("running:") for message in messages)
    assert after == []


def test_role_launch_notices_become_phases_and_timings() -> None:
    progress = CallProgress()
    messages: list[str] = []
    token = bind_progress_sender(messages.append)
    try:
        with tool_call_context("role_start", {}, progress=progress):
            role_launch_progress.begin(uuid.uuid4())
            role_launch_progress.starting()
            role_launch_progress.confirming()
            role_launch_progress.finish()
    finally:
        reset_progress_sender(token)

    assert [row["phase"] for row in progress.timings()] == [
        "role-launch-preparing",
        "role-launch-starting",
        "role-launch-confirming",
    ]
    assert "phase: role-launch-preparing" in messages
    assert "phase: role-launch-confirming" in messages


def test_existing_operation_progress_callbacks_share_the_phase_collector() -> None:
    """Closeout, integration and direct landing report through one shared callback."""

    progress = CallProgress()
    messages: list[str] = []
    token = bind_progress_sender(messages.append)
    try:
        with tool_call_context("worktree_closeout_apply", {}, progress=progress):
            args = WorktreeArgs()
            report_operation_progress(args, "preflight")
            report_operation_progress(args, "code-commit")
            finish_phase()
    finally:
        reset_progress_sender(token)

    assert [row["phase"] for row in progress.timings()] == ["preflight", "code-commit"]
    assert "phase: preflight" in messages
    assert "phase: code-commit" in messages


def test_a_live_worktree_sync_reports_its_phases_and_logs_their_durations(
    tmp_path: Path,
    worktree_services: None,
) -> None:
    fixture = SyncFixture(tmp_path / "sync")
    code_tip = fixture.move_official_code()
    fixture.map_official_memory(code_tip)
    progress = CallProgress()
    messages: list[str] = []
    token = bind_progress_sender(messages.append)
    try:
        with tool_call_context("worktree_sync", {}, progress=progress):
            result = fixture.sync()
    finally:
        reset_progress_sender(token)

    assert result.payload["state"] == "synced"
    names = [row["phase"] for row in progress.timings()]
    for expected in (
        "sync-validate",
        "sync-fetch-source",
        "sync-transaction",
        "sync-code",
        "sync-memory",
        "sync-knowledge-validation",
        "sync-finalize",
    ):
        assert expected in names, names
    assert any(message.startswith("phase: sync-code") for message in messages)
    assert "phaseTimingsMs" not in json.dumps(result.payload)

    log_dir = tmp_path / "coord" / "logs"
    record_tool_call(
        ToolCallRecord(
            tool_name="worktree_sync",
            operation="worktree_sync",
            arguments={},
            caller=ToolCaller(),
            ok=True,
            code=None,
            duration_ms=1.0,
            answer_tokens=1,
            whole_result=result.payload,
            result_bytes=1,
            guard_cut=False,
            needs_detail=False,
            enclosure_dir=None,
            coord_log_dir=log_dir,
            phase_timings_ms=tuple(progress.timings()),
        )
    )
    line = json.loads(next(log_dir.glob("ar-tools-*.jsonl")).read_text(encoding="utf-8"))
    assert line["phaseTimingsMs"] == progress.timings()


_WIRE_CHILD = '''\
"""A real stdio server carrying the production dispatch and progress bridge."""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import agents_remember.mcp.tool_progress as progress_module

progress_module.PROGRESS_HEARTBEAT_SECONDS = float(os.environ["AR_TEST_HEARTBEAT"])

from agents_remember.application.tool_progress import phase  # noqa: E402
from agents_remember.mcp.server import AgentsRememberMCP  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

server = AgentsRememberMCP("progress child")


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
async def phased() -> dict[str, Any]:
    with phase("wire-alpha"):
        await asyncio.sleep(0.06)
    with phase("wire-beta"):
        await asyncio.sleep(0.06)
    return {"ok": True}


@server.tool(annotations=ToolAnnotations(read_only_hint=False))
def held_write() -> dict[str, Any]:
    time.sleep(0.3)
    return {"ok": True}


@server.tool(annotations=ToolAnnotations(read_only_hint=False))
def waiting_write() -> dict[str, Any]:
    return {"ok": True}


server.run()
'''

_TEE = '''\
"""Forward stdio JSON-RPC both ways while logging every frame to one file."""

import subprocess
import sys
import threading

log = open(sys.argv[1], "wb", buffering=0)
proc = subprocess.Popen(sys.argv[2:], stdin=subprocess.PIPE, stdout=subprocess.PIPE)


def pump(source, sink):
    try:
        while True:
            line = source.readline()
            if not line:
                break
            log.write(line)
            sink.write(line)
            sink.flush()
    finally:
        try:
            sink.close()
        except Exception:
            pass


up = threading.Thread(target=pump, args=(sys.stdin.buffer, proc.stdin))
down = threading.Thread(target=pump, args=(proc.stdout, sys.stdout.buffer))
up.start()
down.start()
proc.wait()
up.join(timeout=5)
down.join(timeout=5)
sys.exit(proc.returncode or 0)
'''


def _frame_lines(log: Path) -> list[dict[str, Any]]:
    if not log.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            rows.append(parsed)
    return rows


def test_a_real_stdio_session_sends_progress_frames_only_with_a_token(
    tmp_path: Path,
) -> None:
    child = tmp_path / "progress_child.py"
    child.write_text(_WIRE_CHILD, encoding="utf-8")
    tee = tmp_path / "frame_tee.py"
    tee.write_text(_TEE, encoding="utf-8")
    frames = tmp_path / "frames.jsonl"
    environment = {**os.environ, "AR_TEST_HEARTBEAT": "0.03"}
    server = StdioServerParameters(
        command=sys.executable,
        args=[str(tee), str(frames), sys.executable, str(child)],
        env=environment,
    )

    async def exercise() -> tuple[Any, _ProgressRecorder, list[str]]:
        async with (
            stdio_client(server) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            await session.call_tool("phased", {})
            silent_frames = [
                row for row in _frame_lines(frames) if row.get("method") == "notifications/progress"
            ]
            recorder = _ProgressRecorder()
            loud = await session.call_tool("phased", {}, progress_callback=recorder)
            return loud, recorder, [str(row) for row in silent_frames]

    result, recorder, silent_frames = asyncio.run(exercise())

    assert result.is_error is False
    assert silent_frames == []
    assert "phase: wire-alpha" in recorder.messages
    assert any(message.startswith("running:") for message in recorder.messages)
    wire_methods = [
        row.get("method")
        for row in _frame_lines(frames)
        if row.get("method") == "notifications/progress"
    ]
    assert wire_methods, "no notifications/progress frame reached the wire"


def test_a_real_stdio_session_reports_the_write_lock_wait(tmp_path: Path) -> None:
    child = tmp_path / "progress_child.py"
    child.write_text(_WIRE_CHILD, encoding="utf-8")
    tee = tmp_path / "frame_tee.py"
    tee.write_text(_TEE, encoding="utf-8")
    frames = tmp_path / "frames.jsonl"
    environment = {**os.environ, "AR_TEST_HEARTBEAT": "1.0"}
    server = StdioServerParameters(
        command=sys.executable,
        args=[str(tee), str(frames), sys.executable, str(child)],
        env=environment,
    )

    async def exercise() -> _ProgressRecorder:
        recorder = _ProgressRecorder()
        async with (
            stdio_client(server) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            first = asyncio.create_task(session.call_tool("held_write", {}))
            # load-independent: holds the first writer so the second waits on the lock
            await asyncio.sleep(0.08)
            await session.call_tool("waiting_write", {}, progress_callback=recorder)
            await first
        return recorder

    recorder = asyncio.run(exercise())

    assert "phase: waiting for write lock" in recorder.messages


def test_phase_rows_hold_only_name_and_duration(tmp_path: Path) -> None:
    """Every recorded row is exactly the daily log's phase/duration pair."""

    progress = CallProgress()
    messages: list[str] = []
    token = bind_progress_sender(messages.append)
    try:
        with tool_call_context("worktree_sync", {}, progress=progress), phase("documented"):
            report_tool_progress("inside documented")
    finally:
        reset_progress_sender(token)

    rows = progress.timings()
    assert [row["phase"] for row in rows] == ["documented"]
    assert all(set(row) == {"phase", "elapsedMs"} for row in rows)
    assert rows[0]["elapsedMs"] >= 0
    assert "phase: documented" in messages


def test_a_live_closeout_preview_reports_its_phases(
    tmp_path: Path, worktree_services: None
) -> None:
    """A real preview emits named phases and keeps the durations out of its answer."""

    from agents_remember.application import worktree_tools  # noqa: PLC0415
    from agents_remember.application.worktree_tool_requests import (  # noqa: PLC0415
        CloseoutCommitMessages,
    )
    from agents_remember.kernel.primitives.runtime_config import load_config  # noqa: PLC0415
    from test_closeout_queue import MASTER_A, QueueFixture  # noqa: PLC0415

    queue = QueueFixture(tmp_path, atomic_a=True, memory_mode="external")
    contract = queue.contracts[MASTER_A]
    config = load_config(queue.config_path)
    messages = CloseoutCommitMessages(code="Probe code.", memory="Probe memory.")
    progress = CallProgress()
    sent: list[str] = []
    token = bind_progress_sender(sent.append)
    try:
        with tool_call_context("worktree_closeout_preview", {}, progress=progress):
            result = worktree_tools.worktree_closeout_preview_tool(
                config, str(contract.contract_path), messages
            )
    finally:
        reset_progress_sender(token)
    assert result["ok"] is True
    assert result["state"] == "would-closeout"
    names = [row["phase"] for row in progress.timings()]
    for expected in (
        "closeout-admission",
        "closeout-input",
        "closeout-transaction",
        "closeout-receipt",
    ):
        assert expected in names, names
    assert "phase: closeout-transaction" in sent
    assert "phaseTimingsMs" not in json.dumps(result)
