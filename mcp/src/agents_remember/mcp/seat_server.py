"""A seat's one tool server: a tool session per connection of its socket, and its own ending.

The process is started by a forwarder (``seat/serve.py``), which hands over a socket that already
listens. One server instance serves every connection, so the lock that keeps heavy writers one at
a time is shared by all threads of the seat.

Nothing in the serving of its seat stops this server. It ends itself when it has been idle for a
stated time: no session, and no detached run that is still running. A session lasts until its last
call has left its worker thread, also when its connection is gone before, so a write that outlives
its thread is work too. The ending takes the ordinary way out of the serving function, so the exit
handlers run and the socket's path and the entry in the list of running servers are removed.

SIGTERM, as the explainer's Retire and the sandbox's stop send it, asks the server to end at once.
It then gives up its socket, closes its connections and still lets every call that runs in a worker
thread finish before the process ends.
"""

from __future__ import annotations

import logging
import math
import os
import signal
import socket
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import Any

import anyio
from anyio import to_thread
from anyio.abc import SocketListener, SocketStream
from anyio.streams.buffered import BufferedByteReceiveStream
from mcp.shared.message import SessionMessage
from mcp.types import jsonrpc_message_adapter

from agents_remember.application.runtime import startup as server_startup
from agents_remember.kernel.primitives.runtime_config import (
    ConfigError,
    McpRuntimeConfig,
    load_config,
)
from agents_remember.models.core import ROLE_SEAT_SERVER
from agents_remember.serving.build_info import process_serving_build
from agents_remember.serving.server_bindings import bindings_directory
from agents_remember.serving.server_registry import register_server

from .seat import place, wire
from .seat_serving_record import record_seat_serving
from .server import _process_binding_snapshot, _register_process_binding, create_server
from .serving_way import SEAT_SERVER, ServingWay, declare_serving_way

logger = logging.getLogger(__name__)

IDLE_SECONDS = 30.0
# A forwarder answers the greeting at once; a peer that stays silent is not one.
HELLO_SECONDS = 10.0
# With no session open, a detached run's end is noticed by looking this often.
_RUN_LOOK_SECONDS = 0.5
# The longest wait for the folder's lock at the ending; a forwarder holds it for one server's start.
END_LOCK_SECONDS = 5.0
_LOCK_LOOK_SECONDS = 0.02
# A frame is read whole, however long: the plain server's standard input takes a line of any
# length, and a thread gets the same input contract on either route.
_WHOLE_LINE = sys.maxsize
# The server's error log is its own standard error. It is cut to its end when it has grown to this.
LOG_BYTES = 1024 * 1024
LOG_TAIL_BYTES = 64 * 1024
_LOG_LOOK_SECONDS = 60.0
_GONE = (
    anyio.IncompleteRead,
    anyio.DelimiterNotFound,
    anyio.EndOfStream,
    anyio.ClosedResourceError,
    anyio.BrokenResourceError,
    OSError,
)


@dataclass
class SeatActivity:
    """The connections of one seat server, and whether it has begun to end.

    A connection is arriving until its peer has named itself a forwarder, and a session from then
    on. Only a session is work. A peer that connects and leaves, as a forwarder does that looks
    for dead sockets in the folder, does not start the idle time again.
    """

    sessions: int = 0
    arriving: int = 0
    closing: bool = False
    changed: anyio.Event = field(default_factory=anyio.Event)
    # When the last session ended, on the clock ``idle_for`` reads.
    session_ended: float = -math.inf
    open: set[SocketStream] = field(default_factory=set)

    def _touch(self) -> None:
        self.changed.set()
        self.changed = anyio.Event()

    @contextmanager
    def connection(self, stream: SocketStream) -> Iterator[Callable[[], None]]:
        """One accepted connection; calling what this yields makes it a session."""

        joined = False

        def join() -> None:
            nonlocal joined
            joined = True
            self.arriving -= 1
            self.sessions += 1
            self._touch()

        self.arriving += 1
        self.open.add(stream)
        self._touch()
        try:
            yield join
        finally:
            self.open.discard(stream)
            if joined:
                self.sessions -= 1
                self.session_ended = anyio.current_time()
            else:
                self.arriving -= 1
            self._touch()

    async def hang_up(self) -> None:
        """Close every connection that is still open.

        A session lasts until its last call has left its worker thread, and its connection would
        stay open and silent that long. Closed now, the thread's forwarder hears at once that
        this server is gone: it answers the call in flight and takes the next one to a new server.
        """

        for stream in tuple(self.open):
            with suppress(*_GONE):
                await stream.aclose()

    async def idle_for(self, seconds: float, working: Callable[[], bool]) -> None:
        """Return, with the closing mark set, once there was no session and no work for ``seconds``.

        Work that ends between two looks ended at a moment no look saw. The idle time is counted
        from the first look that finds it ended, never from the last one that found it running:
        so a whole idle time lies after the work's end, and at most one look's interval more.
        """

        quiet_since = anyio.current_time()
        worked = False
        while True:
            while self.sessions:
                await self.changed.wait()
            now = anyio.current_time()
            works = working()
            if works or worked:
                quiet_since = now
            worked = works
            quiet_since = max(quiet_since, self.session_ended)
            remaining = quiet_since + seconds - now
            if remaining <= 0 and not self.arriving:
                # No await since the connections were counted: one accepted from here on sees
                # the mark, is closed without a greeting, and its forwarder, which has sent
                # nothing, looks for a server again.
                self.closing = True
                return
            # An arriving connection becomes a session or leaves; either is a change.
            look = min(remaining, _RUN_LOOK_SECONDS) if remaining > 0 else _RUN_LOOK_SECONDS
            with anyio.move_on_after(look):
                await self.changed.wait()


@dataclass(frozen=True)
class _Seat:
    """What this process serves."""

    config: McpRuntimeConfig
    seat: str
    socket_path: str
    source_digest: str
    idle_seconds: float
    # Gives up the socket's path, once; called under the folder's lock, the listener closes after.
    withdraw: Callable[[], None]
    # Authoritative L51-R1 binding summary carried in wire.greeting for forwarder registration.
    binding_info: dict[str, object] | None = None


def _bound_log(path: str) -> None:
    """Keep the end of this process's error log when it has grown large.

    The log is this process's standard error, opened for appending by its starter, so what is
    written after the cut lands at the new end.
    """

    with suppress(OSError):
        if os.path.getsize(path) <= LOG_BYTES:
            return
        with open(path, "r+b") as log:
            log.seek(-LOG_TAIL_BYTES, os.SEEK_END)
            tail = log.read()
            log.seek(0)
            log.truncate()
            log.write(tail)


async def _keep_log_bounded(path: str) -> None:
    while True:
        await anyio.sleep(_LOG_LOOK_SECONDS)
        await to_thread.run_sync(_bound_log, path)


async def _frames_in(buffered: BufferedByteReceiveStream, into: Any) -> None:
    """Hand the peer's frames to the session until the peer is gone.

    Each frame is read as the plain server reads its standard input (the SDK's stdio reader): a
    whole line of any length, its bytes decoded as UTF-8 with what is not UTF-8 replaced.
    """

    async with into:
        while True:
            try:
                line = await buffered.receive_until(b"\n", _WHOLE_LINE)
            except _GONE:
                return
            try:
                frame: SessionMessage | Exception = SessionMessage(
                    jsonrpc_message_adapter.validate_json(
                        line.decode("utf-8", "replace"), by_name=False
                    )
                )
            except ValueError as error:
                frame = error  # the session answers a frame it cannot read
            with suppress(anyio.ClosedResourceError, anyio.BrokenResourceError):
                await into.send(frame)


async def _frames_out(stream: SocketStream, out_of: Any) -> None:
    """Write the session's frames to the peer until one of the two is gone."""

    async with out_of:
        async for message in out_of:
            data = message.message.model_dump_json(by_alias=True, exclude_unset=True)
            try:
                await stream.send(data.encode("utf-8") + b"\n")
            except _GONE:
                return


async def _tool_session(
    server: Any, stream: SocketStream, buffered: BufferedByteReceiveStream
) -> None:
    """One tool session on one connection, framed as on the standard streams."""

    into, read_stream = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    write_stream, out_of = anyio.create_memory_object_stream[SessionMessage](0)
    async with anyio.create_task_group() as group:
        group.start_soon(_frames_in, buffered, into)
        group.start_soon(_frames_out, stream, out_of)
        # Returns when the peer is gone and every call of this session has left its thread.
        await server.run_session(read_stream, write_stream)
        group.cancel_scope.cancel()


async def _hello(buffered: BufferedByteReceiveStream) -> Mapping[str, object] | None:
    """The forwarder's opening line; ``None`` when the peer is not a forwarder of this protocol."""

    with anyio.move_on_after(HELLO_SECONDS):
        try:
            line = await buffered.receive_until(b"\n", wire.OPENING_LINE_LIMIT)
        except _GONE:
            return None
        fields = wire.read_opening(line, wire.HELLO_WORD)
        if fields is not None and fields.get("protocol") == wire.PROTOCOL_VERSION:
            return fields
    return None


def _note_rejoined(seat: _Seat, hello: Mapping[str, object]) -> None:
    """Write down that a thread came to this server after it had lost one."""

    if hello.get("opened") != wire.OPENED_AFTER_LOSS:
        return
    lost = hello.get("lostDigest")
    reason = (
        f"a thread lost its server of build {lost} and was moved to this build"
        if isinstance(lost, str)
        else "a thread lost its server and joined this one"
    )
    record_seat_serving(seat.config, seat=seat.seat, way=SEAT_SERVER, reason=reason)


async def _serve(server: Any, listening: socket.socket, seat: _Seat) -> None:
    activity = SeatActivity()
    declare_serving_way(
        ServingWay(SEAT_SERVER, socket=seat.socket_path, sessions=lambda: activity.sessions)
    )
    greeting = wire.greeting(seat.source_digest, os.getpid(), seat.binding_info)
    listener = await SocketListener.from_socket(listening)

    async def handle(stream: SocketStream) -> None:
        if activity.closing:
            await stream.aclose()
            return
        with activity.connection(stream) as joined:
            try:
                async with stream:
                    await stream.send(greeting)
                    buffered = BufferedByteReceiveStream(stream)
                    hello = await _hello(buffered)
                    if hello is None:
                        return
                    joined()
                    await to_thread.run_sync(_note_rejoined, seat, hello)
                    await _tool_session(server, stream, buffered)
            except _GONE:
                pass
            except Exception:
                # One thread's broken session must not end the seat's other sessions.
                logger.exception("a seat session ended with an error")

    async def accept_connections() -> None:
        # Closing the listener during shutdown wakes accept() with ClosedResourceError.
        with suppress(anyio.ClosedResourceError):
            await listener.serve(handle, group)

    async with anyio.create_task_group() as group:
        group.start_soon(accept_connections)
        # The log's keeper is gone before the ending: the log's name is then no longer this
        # server's.
        async with anyio.create_task_group() as while_serving:
            while_serving.start_soon(_keep_log_bounded, place.log_path(seat.socket_path))
            await _until_ending(activity, seat.idle_seconds)
            while_serving.cancel_scope.cancel()
        with anyio.CancelScope(shield=True):
            lock = await _folder_lock(os.path.dirname(seat.socket_path))
            try:
                # The path goes first: from here on a forwarder finds no socket and starts a server.
                seat.withdraw()
                await listener.aclose()
            finally:
                if lock is not None:
                    os.close(lock)
            await activity.hang_up()
        group.cancel_scope.cancel()


async def _folder_lock(folder: str) -> int | None:
    """The folder's lock for this server's ending; ``None`` when it is not free within the time.

    A forwarder holds the lock while it starts a server, so a server ends between two starts and
    not during one. A holder that keeps the lock does not keep this server: what the server does
    under the lock is safe in its order alone, and the server ends without it.
    """

    try:
        descriptor = place.open_lock(folder)
    except OSError:
        return None
    with anyio.move_on_after(END_LOCK_SECONDS):
        while not place.try_lock(descriptor):
            await anyio.sleep(_LOCK_LOOK_SECONDS)
        return descriptor
    os.close(descriptor)
    return None


# The module that keeps this process's detached runs.
_DETACHED_RUNS = "agents_remember.application.memory_quality.runs"


def _detached_run_running() -> bool:
    """Whether a detached run of this process has not ended.

    The runs' module is looked up among the loaded ones and never imported here. It brings some
    300 modules of the product with it, which the first call of its tool loads; imported for this
    look they would be loaded before the first answer of every seat. A process that has not
    loaded the module has started no run.
    """

    runs = sys.modules.get(_DETACHED_RUNS)
    return runs is not None and runs.running_quality_runs() > 0


async def _until_ending(activity: SeatActivity, idle_seconds: float) -> None:
    """Until the server has been idle long enough, or is asked to end by SIGTERM."""

    async with anyio.create_task_group() as watch:

        async def asked_to_end() -> None:
            with anyio.open_signal_receiver(signal.SIGTERM) as signals:
                async for _ in signals:
                    activity.closing = True
                    watch.cancel_scope.cancel()
                    return

        watch.start_soon(asked_to_end)
        await activity.idle_for(idle_seconds, _detached_run_running)
        watch.cancel_scope.cancel()


def _this_build(options: Mapping[str, str]) -> str | None:
    """The loaded build's identity when the socket this process was given is named after it."""

    path = options["--socket"]
    loaded = process_serving_build().source_digest
    if loaded is None:
        return None
    named = place.socket_path(os.path.dirname(path), options["--seat"], options["--config"], loaded)
    return loaded if named == path else None


_GREETING_REASON_LIMIT = 400


def _greeting_binding_info(config: McpRuntimeConfig) -> dict[str, object]:
    """Authoritative binding summary passed to forwarders in ``wire.greeting``."""
    binding_state, binding, unreadable_reason = _process_binding_snapshot()
    return {
        "bindingsDir": str(bindings_directory(config)),
        "configPath": str(config.config_path),
        "bindingState": binding_state,
        "binding": binding.model_dump(mode="json") if binding is not None else None,
        "unreadableReason": (
            unreadable_reason[:_GREETING_REASON_LIMIT] if unreadable_reason is not None else None
        ),
    }


def run_seat_server(
    options: Mapping[str, str], listening: socket.socket, withdraw: Callable[[], None]
) -> int:
    """Serve the seat on ``listening`` until the server ends itself. Returns the exit code."""

    server_startup.declare_mcp_process()
    try:
        config = load_config(options["--config"])
    except ConfigError as error:
        sys.stderr.write(f"seat server: {error}\n")
        return 2
    server_startup.prepare_mcp_process()
    source_digest = _this_build(options)
    if source_digest is None:
        # The starter named the socket after the build it read; this process loaded another.
        sys.stderr.write("seat server: the installed build changed while this server started\n")
        return 3
    seat = _Seat(
        config=config,
        seat=options["--seat"],
        socket_path=options["--socket"],
        source_digest=source_digest,
        idle_seconds=float(options.get("--idle-seconds", IDLE_SECONDS)),
        withdraw=withdraw,
        binding_info=_greeting_binding_info(config),
    )
    cleanup = register_server(config, ROLE_SEAT_SERVER)
    cleanup_binding: Callable[[], None] | None = None
    try:
        cleanup_binding = _register_process_binding(config, detached=True)
        anyio.run(_serve, create_server(config), listening, seat)
    finally:
        try:
            if cleanup_binding is not None:
                cleanup_binding()
        finally:
            cleanup()
    return 0
