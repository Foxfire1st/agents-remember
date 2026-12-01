"""One server instance for all sessions of a seat, and when that server ends itself.

The serving function runs in this process on a real Unix socket, with tools of the test's own, so
that a case decides when a writer or a detached run ends. Each wait is for an event or a state; the
idle time is short and only ever waited out to show that the server is still there. A server's
idle clock runs from its start, so until a case's first peer is in, the server counts the case's
wait for it as work.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import socket
import tempfile
import threading
import time
import unittest
from io import BytesIO, StringIO, TextIOWrapper
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import patch

import anyio
from agents_remember.application.memory_quality import runs
from agents_remember.application.memory_scope import MemoryScopeIdentity
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.mcp import seat_server
from agents_remember.mcp.seat import place, wire
from agents_remember.mcp.server import AgentsRememberMCP, create_server
from agents_remember.mcp.serving_way import ServingWay, declare_serving_way, serving_way_payload
from agents_remember_test_support.testing.waits import HANG_GUARD_SECONDS, async_wait_until
from anyio.streams.buffered import BufferedByteReceiveStream
from mcp.server.stdio import stdio_server
from mcp.types import ToolAnnotations

IDLE_SECONDS = 0.2
# Several idle times: long enough to show that a server which should stay has stayed.
STAYS_SECONDS = 5 * IDLE_SECONDS
DIGEST = "sha256:" + "ab" * 32


class _Peer:
    """One forwarder's side of a connection: the opening lines, then tool frames."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer
        self._next_id = 0

    @classmethod
    async def joined(cls, path: str) -> _Peer:
        peer = cls(*await asyncio.open_unix_connection(path))
        opening = await asyncio.wait_for(peer.reader.readline(), HANG_GUARD_SECONDS)
        greeting = wire.read_opening(opening, wire.GREETING_WORD)
        assert greeting is not None and greeting["digest"] == DIGEST, greeting
        peer.writer.write(wire.hello(wire.OPENED_AT_START))
        await peer.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "seat-test", "version": "0"},
            },
        )
        peer.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return peer

    def send(self, message: dict[str, Any]) -> None:
        self.writer.write(json.dumps(message).encode("utf-8") + b"\n")

    def ask(self, method: str, params: dict[str, Any]) -> int:
        self._next_id += 1
        self.send({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params})
        return self._next_id

    async def answer(self, identity: int) -> dict[str, Any]:
        while True:
            line = await asyncio.wait_for(self.reader.readline(), HANG_GUARD_SECONDS)
            assert line, "the server closed the session"
            frame = json.loads(line)
            if frame.get("id") == identity and "method" not in frame:
                return frame

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return await self.answer(self.ask(method, params))

    def call(self, tool: str) -> int:
        return self.ask("tools/call", {"name": tool, "arguments": {}})

    async def leave(self) -> None:
        self.writer.close()
        await self.writer.wait_closed()


class SeatServerSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="ars-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.addCleanup(declare_serving_way, ServingWay())
        self.path = str(self.folder / "seat.sock")
        self.withdrawn = threading.Event()
        self.server = AgentsRememberMCP("seat session test")
        self.entered: list[float] = []
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.intervals: list[tuple[float, float]] = []
        # The idle clock runs from the server's start, so a first peer that a loaded machine
        # accepts late would find a server that has begun to end. While the case awaits that
        # peer, the server counts the wait as work; its detached runs still count beside it.
        self.peer_awaited = True
        detached_running = seat_server._detached_run_running
        self.enterContext(
            patch.object(
                seat_server,
                "_detached_run_running",
                lambda: self.peer_awaited or detached_running(),
            )
        )

        @self.server.tool(annotations=ToolAnnotations(read_only_hint=False))
        def writer() -> dict[str, Any]:
            began = time.monotonic()
            self.entered.append(began)
            assert self.release.wait(HANG_GUARD_SECONDS), "the test never released the writer"
            self.intervals.append((began, time.monotonic()))
            return {"ok": True}

    def _serve(self) -> asyncio.Task[None]:
        listening = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listening.bind(self.path)
        listening.listen()
        seat = seat_server._Seat(
            config=cast("Any", SimpleNamespace(coordination_root=self.folder)),
            seat="seat-a",
            socket_path=self.path,
            source_digest=DIGEST,
            idle_seconds=IDLE_SECONDS,
            withdraw=self.withdrawn.set,
        )
        task = asyncio.create_task(seat_server._serve(self.server, listening, seat))
        self.addCleanup(task.cancel)
        return task

    async def _first_peer(self) -> _Peer:
        """The case's first session; from then on only the server's own work keeps it."""

        peer = await _Peer.joined(self.path)
        self.peer_awaited = False
        return peer

    async def _entered(self, count: int) -> None:
        await async_wait_until(
            lambda: len(self.entered) >= count, f"writer {count} to enter its thread"
        )

    async def test_writers_of_two_sessions_share_the_lock_and_run_one_at_a_time(self) -> None:
        serving = self._serve()
        first, second = await self._first_peer(), await _Peer.joined(self.path)
        self.assertEqual(serving_way_payload().sessions, 2)
        waiting: asyncio.Queue[None] = asyncio.Queue()

        class ObservedLock(asyncio.Lock):
            async def acquire(self) -> Literal[True]:
                if self.locked():
                    waiting.put_nowait(None)
                return await super().acquire()

        self.server._synchronous_write_lock = ObservedLock()
        one = first.call("writer")
        await self._entered(1)
        two = second.call("writer")
        # The second session's writer has reached the lock the first one holds.
        await asyncio.wait_for(waiting.get(), HANG_GUARD_SECONDS)
        self.assertEqual(len(self.entered), 1)

        self.release.set()

        self.assertIn("result", await first.answer(one))
        self.assertIn("result", await second.answer(two))
        (began_one, ended_one), (began_two, _) = sorted(self.intervals)
        self.assertLessEqual(ended_one, began_two)
        self.assertGreater(ended_one, began_one)
        await first.leave()
        await second.leave()
        await asyncio.wait_for(serving, HANG_GUARD_SECONDS)

    async def test_the_server_stays_while_a_call_of_a_session_that_left_still_runs(self) -> None:
        serving = self._serve()
        peer = await self._first_peer()
        peer.call("writer")
        await self._entered(1)
        await peer.leave()

        await asyncio.sleep(STAYS_SECONDS)
        self.assertFalse(serving.done(), "the server ended under a writer that still ran")
        self.assertFalse(self.withdrawn.is_set())

        self.release.set()
        await asyncio.wait_for(serving, HANG_GUARD_SECONDS)
        self.assertTrue(self.withdrawn.is_set())

    async def test_a_server_asked_to_end_hangs_up_while_a_call_of_the_session_still_runs(
        self,
    ) -> None:
        serving = self._serve()
        peer = await self._first_peer()
        peer.call("writer")
        await self._entered(1)

        os.kill(os.getpid(), signal.SIGTERM)

        # The thread hears now that its server is gone, not when its call is over: its forwarder
        # can answer the call and take the next one to a new server.
        self.assertEqual(await asyncio.wait_for(peer.reader.read(), HANG_GUARD_SECONDS), b"")
        self.assertTrue(self.withdrawn.is_set())
        # The call's work is not cut off: the server waits for it.
        self.assertFalse(serving.done(), "the server ended under a writer that still ran")
        self.assertEqual(self.intervals, [])

        self.release.set()
        await asyncio.wait_for(serving, HANG_GUARD_SECONDS)
        self.assertEqual(len(self.intervals), 1)
        await peer.leave()

    async def test_the_server_stays_under_a_running_detached_run_and_ends_after_it(self) -> None:
        self.addCleanup(runs._registry.clear)
        finish = threading.Event()
        self.addCleanup(finish.set)
        identity = runs.QualityRunIdentity(
            repo_id="repo",
            scope=MemoryScopeIdentity(
                authority="leaf",
                authority_path="/scope",
                code_root="/code",
                onboarding_root="/memory/onboarding",
            ),
            checks=("check",),
            detail_limit=1,
            publish_curator_report=False,
        )

        def detached() -> dict[str, object]:
            assert finish.wait(HANG_GUARD_SECONDS), "the test never ended the detached run"
            return {"ok": True}

        serving = self._serve()
        peer = await self._first_peer()
        admission = runs.start_quality_run(identity, detached)
        await peer.leave()

        await asyncio.sleep(STAYS_SECONDS)
        self.assertFalse(serving.done(), "the server ended under a detached run")

        finish.set()
        # The finished run is never fetched: a result nobody asked for does not keep the server.
        await asyncio.wait_for(serving, HANG_GUARD_SECONDS)
        snapshot = runs.poll_quality_run("repo", cast("str", admission.run_id))
        self.assertEqual(snapshot.status if snapshot else None, "completed")

    async def test_peers_that_never_name_themselves_do_not_keep_the_server(self) -> None:
        with patch.object(seat_server, "HELLO_SECONDS", IDLE_SECONDS):
            serving = self._serve()
            reader, writer = await asyncio.open_unix_connection(self.path)
            opening = await asyncio.wait_for(reader.readline(), HANG_GUARD_SECONDS)
            self.assertTrue(opening.startswith(wire.GREETING_WORD))
            # The greeted peer is counted: from here on the server's idle clock is its own.
            self.peer_awaited = False
            # That peer sends nothing. Others connect and leave at once, again and again, as a
            # forwarder does that looks for dead sockets in the folder. None of them is a session:
            # the idle time runs on under them, and the server ends.
            guard = time.monotonic() + HANG_GUARD_SECONDS
            peers = 0
            while not serving.done():
                self.assertLess(time.monotonic(), guard, f"the server stayed under {peers} peers")
                with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX) as peer:
                    peer.connect(self.path)
                peers += 1
                await asyncio.sleep(IDLE_SECONDS / 4)

            self.assertEqual(await asyncio.wait_for(reader.read(), HANG_GUARD_SECONDS), b"")
            await serving
        writer.close()

    async def test_an_ending_server_gives_up_its_socket_under_the_folders_lock(self) -> None:
        # No peer comes to these servers: each idle clock runs from its server's start.
        self.peer_awaited = False
        held = place.open_lock(str(self.folder))
        freed: list[int] = []

        def free() -> None:
            if not freed:
                freed.append(held)
                os.close(held)

        self.addCleanup(free)
        self.assertTrue(place.try_lock(held))
        take = place.try_lock
        refused: list[int] = []

        def try_lock(descriptor: int) -> bool:
            taken = take(descriptor)
            if not taken:
                refused.append(descriptor)
            return taken

        with (
            patch.object(seat_server, "END_LOCK_SECONDS", HANG_GUARD_SECONDS),
            patch.object(place, "try_lock", try_lock),
        ):
            serving = self._serve()

            # A forwarder holds the lock while it starts a server. The server asks for the lock
            # only once it has begun to end, and then it waits for it.
            await async_wait_until(lambda: refused, "the ending server to ask for the lock")
            await asyncio.sleep(STAYS_SECONDS)
            self.assertFalse(self.withdrawn.is_set(), "the socket was given up beside the lock")
            # A thread that arrives meanwhile is not greeted, so it looks for a server again.
            reader, writer = await asyncio.open_unix_connection(self.path)
            self.assertEqual(await asyncio.wait_for(reader.read(), HANG_GUARD_SECONDS), b"")
            writer.close()
            self.assertFalse(serving.done())

            free()
            await asyncio.wait_for(serving, HANG_GUARD_SECONDS)
        self.assertTrue(self.withdrawn.is_set())

        # A holder that never frees the lock does not keep a server: it ends after a stated time.
        os.unlink(self.path)
        self.withdrawn.clear()
        kept = place.open_lock(str(self.folder))
        self.addCleanup(os.close, kept)
        self.assertTrue(place.try_lock(kept))
        with patch.object(seat_server, "END_LOCK_SECONDS", IDLE_SECONDS):
            await asyncio.wait_for(self._serve(), HANG_GUARD_SECONDS)
        self.assertTrue(self.withdrawn.is_set())


class SeatIdleClockTests(unittest.TestCase):
    """The idle time on a clock of the test's own, which moves by one look at each reading."""

    def test_a_whole_idle_time_lies_after_work_that_ended_between_two_looks(self) -> None:
        look = 0.5
        ended = 29.25  # between the looks at 29.0 and 29.5
        readings: list[float] = []

        def current_time() -> float:
            readings.append(len(readings) * look)
            return readings[-1]

        async def idle() -> None:
            activity = seat_server.SeatActivity()
            with (
                patch.object(seat_server.anyio, "current_time", current_time),
                patch.object(seat_server, "_RUN_LOOK_SECONDS", 0.001),
            ):
                await activity.idle_for(30.0, lambda: readings[-1] < ended)
            self.assertTrue(activity.closing)

        anyio.run(idle)

        # The server stayed through the whole idle time after the work's end, and ended within
        # one look of it, far inside the margin of ten seconds.
        self.assertGreaterEqual(readings[-1] - ended, 30.0)
        self.assertLessEqual(readings[-1] - ended, 30.0 + look)


def _read_by(reader: str, data: bytes) -> list[Any]:
    """What a session is handed for ``data``: by the seat's socket reader or by plain stdio."""

    async def by_socket() -> list[Any]:
        into, handed = anyio.create_memory_object_stream[Any](1)
        wire_in, wire_out = anyio.create_memory_object_stream[bytes](len(data) // 65536 + 2)
        async with wire_in, wire_out, handed:
            for start in range(0, len(data), 65536):
                await wire_in.send(data[start : start + 65536])
            wire_in.close()
            async with anyio.create_task_group() as group:
                group.start_soon(seat_server._frames_in, BufferedByteReceiveStream(wire_out), into)
                items = [item async for item in handed]
        return items

    async def by_stdio() -> list[Any]:
        # The plain server's standard input, wrapped as the SDK wraps it.
        stdin = anyio.wrap_file(TextIOWrapper(BytesIO(data), encoding="utf-8", errors="replace"))
        async with (
            stdio_server(stdin, anyio.wrap_file(StringIO())) as (read_stream, write_stream),
            read_stream,
            write_stream,
        ):
            return [item async for item in read_stream]

    return anyio.run(by_socket if reader == "socket" else by_stdio)


def _as_seen(item: Any) -> object:
    if isinstance(item, Exception):
        return "unreadable"
    return item.message.model_dump(by_alias=True, exclude_none=True)


class SeatFrameTests(unittest.TestCase):
    def test_the_seats_socket_hands_the_session_what_plain_stdio_hands_it(self) -> None:
        long_text = b"a" * (2 * 1024 * 1024)
        frames = [
            b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
            # A byte that is not UTF-8 inside a string: replaced, the call still reads.
            b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"x","arguments":'
            b'{"text":"caf\xe9"}}}',
            # A line that is not a message: the session answers it, its connection stays.
            b"not a message",
            # A frame far longer than one read of the socket, read whole.
            b'{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"x","arguments":'
            b'{"text":"' + long_text + b'"}}}',
            b'{"jsonrpc":"2.0","id":5,"method":"ping"}',
        ]
        data = b"\n".join(frames) + b"\n"

        by_socket = [_as_seen(item) for item in _read_by("socket", data)]
        by_stdio = [_as_seen(item) for item in _read_by("stdio", data)]

        self.assertEqual(len(by_socket), len(frames))
        self.assertEqual(by_socket, by_stdio)
        self.assertEqual(by_socket[2], "unreadable")
        self.assertEqual(
            len(cast("Any", by_socket[3])["params"]["arguments"]["text"]), len(long_text)
        )


class SeatServerLogTests(unittest.TestCase):
    def test_a_grown_error_log_is_cut_to_its_end_and_a_small_one_is_left(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log = Path(temporary) / "seat.log"
            for size in (seat_server.LOG_BYTES + 1, 4 * seat_server.LOG_BYTES):
                with self.subTest(size=size):
                    body = bytes(range(256)) * (size // 256 + 1)
                    log.write_bytes(body[:size])
                    seat_server._bound_log(str(log))
                    self.assertEqual(
                        log.read_bytes(), body[size - seat_server.LOG_TAIL_BYTES : size]
                    )
            small = b"x" * seat_server.LOG_BYTES
            log.write_bytes(small)
            seat_server._bound_log(str(log))
            self.assertEqual(log.read_bytes(), small)


class SeatSessionBridgeTests(unittest.IsolatedAsyncioTestCase):
    """Public-API ``run_session`` bridge serves extensions, resources, and tool errors."""

    async def test_run_session_serves_extensions_resources_and_tool_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = McpRuntimeConfig(
                config_path=root / "settings.json",
                coordination_root=root / "coordination",
                workspace_root=root,
                transcript_root=root / "logs",
            )
            server = create_server(config)
            c2s_send, c2s_recv = anyio.create_memory_object_stream[Any](8)
            s2c_send, s2c_recv = anyio.create_memory_object_stream[Any](8)

            async def _ask(req_id: int, method: str, params: dict[str, Any] | None = None) -> Any:
                payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
                if params is not None:
                    payload["params"] = params
                await c2s_send.send(
                    seat_server.SessionMessage(
                        seat_server.jsonrpc_message_adapter.validate_python(payload, by_name=False)
                    )
                )
                return (await s2c_recv.receive()).message.model_dump(
                    by_alias=True, exclude_none=True
                )

            async with c2s_send, c2s_recv, s2c_send, s2c_recv, anyio.create_task_group() as group:
                group.start_soon(server.run_session, c2s_recv, s2c_send)
                init = await _ask(
                    1,
                    "initialize",
                    {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"extensions": {"io.modelcontextprotocol/skills": {}}},
                        "clientInfo": {"name": "bridge-test", "version": "0"},
                    },
                )
                self.assertIn(
                    "io.modelcontextprotocol/skills", init["result"]["capabilities"]["extensions"]
                )
                await c2s_send.send(
                    seat_server.SessionMessage(
                        seat_server.jsonrpc_message_adapter.validate_python(
                            {"jsonrpc": "2.0", "method": "notifications/initialized"},
                            by_name=False,
                        )
                    )
                )
                skills = await _ask(2, "skills/list", {})
                self.assertTrue(skills["result"]["skills"])
                index = await _ask(3, "resources/read", {"uri": "skill://index.json"})
                self.assertTrue(index["result"]["contents"])
                bad = await _ask(
                    4, "tools/call", {"name": "no_such_tool_for_bridge_test", "arguments": {}}
                )
                self.assertTrue(bad["result"]["isError"])
                await c2s_send.aclose()
                await s2c_recv.aclose()


if __name__ == "__main__":
    unittest.main()
