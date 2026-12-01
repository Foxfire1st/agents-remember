"""A seat's threads, its forwarders and its one server, as real processes.

Each case starts the forwarder command a harness would start and speaks the tool protocol to it.
The waits are for an event (an answer, a process gone, a file gone) under a wide hang guard, and a
thread's time to fall back is long, so a slow machine does not fail a case. The fallback's own
cases are in ``test_seat_forwarder_fallback.py``.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import socket
import stat
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from agents_remember.application.agent_binding import AgentBinding
from agents_remember.kernel import source_digest
from agents_remember.mcp.seat import place, wire
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.serving.server_bindings import ServerBindingRecord
from agents_remember_test_support.testing.waits import HANG_GUARD_SECONDS, wait_until
from seat_forwarder_support import (
    BOUND_SECONDS,
    FORWARDER,
    LONG_TOTAL,
    SeatWorld,
    Thread,
    alive,
    has_unread_bytes,
    holds_connection,
)

SERVER_RESTARTED = -32001
SERVER_UNREACHABLE = -32002
RELOAD_SEAT = -32003


@pytest.fixture
def world() -> Iterator[SeatWorld]:
    made = SeatWorld()
    try:
        yield made
    finally:
        made.close()


def _serving(world: SeatWorld, thread: Thread) -> dict[str, Any]:
    serving = thread.server_info()["serving"]
    world.note_server(serving["pid"])
    return serving


def _a_call_in_flight_then_the_server_dies(thread: Thread, server: int) -> int:
    """Send a call the server never answers, and kill the server once the call is in flight.

    A stopped server leaves the call in its socket. Killed before the call waits there, the
    server would not have had it, and the thread would send it to the next server as unsent.
    """

    os.kill(server, signal.SIGSTOP)
    in_flight = thread.ask("tools/call", {"name": "server_info", "arguments": {}})
    wait_until(lambda: has_unread_bytes(thread.process.pid), "the call to reach the server")
    os.kill(server, signal.SIGKILL)
    return in_flight


def _waits_for_the_lock(world: SeatWorld, thread: Thread) -> bool:
    """Whether the thread's forwarder holds the folder's lock file open: it waits to take it."""

    lock = str(world.folder / place.LOCK_NAME)
    with contextlib.suppress(OSError):
        for descriptor in os.listdir(f"/proc/{thread.process.pid}/fd"):
            with contextlib.suppress(OSError):
                if os.readlink(f"/proc/{thread.process.pid}/fd/{descriptor}") == lock:
                    return True
    return False


def test_twenty_threads_that_start_at_once_share_one_server(world: SeatWorld) -> None:
    pictures: list[dict[str, Any]] = []

    def open_and_ask(thread: Thread) -> None:
        thread.open()
        pictures.append(_serving(world, thread))

    # Every forwarder has found no server and waits for the folder's lock when it is let go:
    # all twenty contend for the start at the same moment.
    with world.lock_held():
        threads = [world.thread("seat-a") for _ in range(20)]
        workers = [threading.Thread(target=open_and_ask, args=(thread,)) for thread in threads]
        for worker in workers:
            worker.start()
        wait_until(
            lambda: all(_waits_for_the_lock(world, thread) for thread in threads),
            "all twenty threads to wait for the folder's lock",
        )
        assert world.sockets() == [] and world.seat_servers() == []
    for worker in workers:
        worker.join()

    assert len(pictures) == 20
    assert {picture["way"] for picture in pictures} == {"seat server"}
    assert len({picture["pid"] for picture in pictures}) == 1
    assert world.seat_servers() == [pictures[0]["pid"]], "one server process was started"
    assert len(world.sockets()) == 1
    # The list of running servers shows what runs: one server for the seat's twenty threads.
    info = threads[0].server_info()
    assert info["runningServers"]["roles"] == {"mcp-seat": 1}
    assert [(server["role"], server["pid"]) for server in info["runningServers"]["recent"]] == [
        ("mcp-seat", pictures[0]["pid"])
    ]
    assert info["serving"]["sessions"] == 20
    assert [record["role"] for record in world.records()] == ["mcp-seat"]


@pytest.fixture
def runtime_folder(world: SeatWorld) -> Iterator[Path]:
    """The first place of the world's threads, in a runtime folder that does not exist yet."""

    root = Path(tempfile.mkdtemp(prefix="arr-", dir="/tmp"))
    world.runtime_folder = root / "run" / "ar"
    try:
        yield world.runtime_folder
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_a_seat_keeps_its_one_server_when_the_runtime_folder_appears(
    world: SeatWorld, runtime_folder: Path
) -> None:
    # No runtime folder: the first thread's server starts in the second place.
    first = world.thread("seat-a")
    first.open()
    server = _serving(world, first)["pid"]
    assert len(world.sockets()) == 1

    # The runtime folder appears while the first thread's connection stays open. The next
    # thread's place is the first place now; it finds the seat's server in the second.
    runtime_folder.parent.mkdir(mode=0o700)
    second = world.thread("seat-a")
    second.open()

    assert (_serving(world, second)["pid"], _serving(world, first)["sessions"]) == (server, 2)
    assert list(runtime_folder.iterdir()) == [], "nothing was started in the first place"
    assert len(world.sockets()) == 1


def test_a_seat_whose_runtime_folder_goes_has_two_servers_until_the_first_has_ended(
    world: SeatWorld, runtime_folder: Path
) -> None:
    """The stated limit: the first place's socket goes with its folder, and a thread that starts
    after it starts a server in the second place; each server ends by its idle rule."""

    runtime_folder.parent.mkdir(mode=0o700)
    first = world.thread("seat-a", idle=1.0)
    first.open()
    before = _serving(world, first)["pid"]
    shutil.rmtree(runtime_folder.parent)

    second = world.thread("seat-a", idle=1.0)
    second.open()
    after = _serving(world, second)["pid"]

    assert after != before
    assert first.server_info()["serving"]["pid"] == before, "the first thread keeps its server"
    assert len(world.sockets()) == 1, "the second server's socket is in the second place"
    assert (first.close(), second.close()) == (0, 0)
    for server in (before, after):
        world.wait_gone(server, "each server to end by its idle rule")


def test_the_server_ends_after_its_idle_time_and_leaves_nothing(world: SeatWorld) -> None:
    thread = world.thread("seat-a", idle=1.0)
    thread.open()
    server = _serving(world, thread)["pid"]
    # Three idle times with the session open: an open session keeps the server.
    for _ in range(3):
        # load-independent: idle time must pass with the session open; load only lengthens it
        threading.Event().wait(1.0)
        assert thread.server_info()["serving"]["pid"] == server

    assert thread.close() == 0

    world.wait_gone(server, "the idle server to end")
    wait_until(lambda: world.files() == {"lock"}, "the socket and the log to be removed")
    assert world.records() == []


def test_a_dead_servers_socket_is_replaced_and_its_log_kept_short(world: SeatWorld) -> None:
    first = world.thread("seat-a")
    first.open()
    dead = _serving(world, first)["pid"]
    os.kill(dead, signal.SIGKILL)
    world.wait_gone(dead, "the killed server to be gone")
    left = world.sockets()
    assert len(left) == 1, "a killed server leaves its socket file"

    second = world.thread("seat-a")
    second.open()
    serving = _serving(world, second)

    assert serving["pid"] != dead
    assert world.sockets() == left, "the same seat and build have the same one socket"
    assert world.files() == {"lock", "crashes.log", left[0], left[0][:-5] + ".log"}
    assert (world.folder / "crashes.log").stat().st_size <= 256 * 1024


def test_a_server_lost_between_two_calls_costs_no_call(world: SeatWorld) -> None:
    thread = world.thread("seat-a")
    thread.open()
    lost = _serving(world, thread)["pid"]
    os.kill(lost, signal.SIGKILL)
    world.wait_gone(lost, "the killed server to be gone")

    serving = _serving(world, thread)

    assert serving["way"] == "seat server"
    assert serving["pid"] != lost
    lines = world.serving_lines()
    assert [(line["way"], line["seat"], line["pid"]) for line in lines] == [
        ("seat server", "seat-a", serving["pid"])
    ]
    assert "lost its server" in lines[0]["reason"]


def test_a_calls_attempt_whose_build_read_never_returns_fails_by_its_deadline(
    world: SeatWorld,
) -> None:
    world.reads_can_hang()
    # The product's own deadline: the case holds the call's attempt to the bound itself.
    thread = world.thread("seat-a", total=None)
    thread.open()
    lost = _serving(world, thread)["pid"]
    os.kill(lost, signal.SIGKILL)
    world.wait_gone(lost, "the killed server to be gone")
    world.reads_hang.touch()

    asked = time.monotonic()
    answer = thread.answer(thread.ask("tools/call", {"name": "server_info"}), HANG_GUARD_SECONDS)
    answered = time.monotonic() - asked

    assert answer["error"]["code"] == SERVER_UNREACHABLE
    assert "the build's source was not read within the time" in answer["error"]["message"]
    assert answered <= BOUND_SECONDS
    reader, kept = world.stuck_reader()
    world.wait_gone(reader, "the stuck reader to be ended")
    assert world.seat_servers() == [], "no server was started for the call"
    thread.close()
    thread.output_ends()
    # The child the reader left holds all the reader held, and the harness's output still ended.
    assert alive(kept)


def test_a_call_in_flight_when_the_server_dies_says_its_outcome_is_not_known(
    world: SeatWorld,
) -> None:
    thread = world.thread("seat-a")
    thread.open()
    lost = _serving(world, thread)["pid"]
    in_flight = _a_call_in_flight_then_the_server_dies(thread, lost)

    answer = thread.answer(in_flight)

    assert answer["error"]["code"] == SERVER_RESTARTED
    assert "restarted" in answer["error"]["message"]
    assert "outcome is not known" in answer["error"]["message"]
    assert "did not run" not in answer["error"]["message"]
    assert _serving(world, thread)["pid"] != lost


def test_a_server_asked_to_end_leaves_as_an_idle_one_does(world: SeatWorld) -> None:
    thread = world.thread("seat-a", idle=600.0)
    thread.open()
    server = _serving(world, thread)["pid"]
    (socket_name,) = world.sockets()
    assert stat.S_IMODE((world.folder / socket_name).stat().st_mode) == 0o600

    os.kill(server, signal.SIGTERM)

    world.wait_gone(server, "the server to end on SIGTERM")
    assert world.files() == {"lock"}, "its socket and its log are gone, as after a normal end"
    assert world.records() == []


def _closes_before_its_greeting(path: str) -> bool:
    """Whether the server on ``path`` closes a new connection unanswered, as one that is ending."""

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(HANG_GUARD_SECONDS)
        try:
            probe.connect(path)
        except OSError as error:
            raise AssertionError(f"the server left before it was seen ending: {error}") from None
        return probe.recv(1) == b""


def test_a_thread_that_arrives_while_the_server_ends_is_served_and_loses_nothing(
    world: SeatWorld,
) -> None:
    first = world.thread("seat-a", idle=0.5)
    first.open()
    ending = _serving(world, first)["pid"]
    path = world.socket_path("seat-a")
    with world.lock_held():
        # An idle server gives up its socket under the folder's lock: held here, the server
        # begins its ending and waits for the lock with its socket in place.
        assert first.close() == 0
        wait_until(lambda: _closes_before_its_greeting(path), "the idle server to begin its end")
        # Stopped there, it neither stops waiting for the lock nor takes a connection. The one
        # step of the case with a time: a probe and a signal within the server's wait for the
        # lock (the seat server's END_LOCK_SECONDS).
        os.kill(ending, signal.SIGSTOP)
        assert os.path.lexists(path), "the server was not stopped within its wait for the lock"
        arriving = world.thread("seat-a")
        opening = arriving.begin()
        call = arriving.ask("tools/call", {"name": "server_info", "arguments": {}})
        wait_until(
            lambda: holds_connection(arriving.process.pid), "the thread to reach the ending server"
        )
    os.kill(ending, signal.SIGCONT)

    assert "result" in arriving.answer(opening)
    answer = arriving.answer(call)
    serving = json.loads(answer["result"]["content"][0]["text"])["serving"]
    world.note_server(serving["pid"])
    # An ending server greets nobody: the thread's calls went to the next server, all of them.
    assert (serving["way"], serving["sessions"]) == ("seat server", 1)
    assert serving["pid"] != ending
    world.wait_gone(ending, "the ending server to end")
    (socket_name,) = world.sockets()
    assert world.files() == {"lock", socket_name, socket_name[:-5] + ".log"}
    assert [record["pid"] for record in world.records()] == [serving["pid"]]
    assert world.serving_lines() == [], "no thread fell back or lost a server"


@pytest.mark.parametrize("killed", [2, 6])
def test_what_killed_servers_leave_is_removed_by_the_next_start(
    world: SeatWorld, killed: int
) -> None:
    threads = [world.thread(f"seat-{number}") for number in range(killed)]
    for thread in threads:
        thread.open()
    for thread in threads:
        os.kill(_serving(world, thread)["pid"], signal.SIGKILL)
    for pid in list(world.seen_servers):
        world.wait_gone(pid, "a killed server to be gone")
    assert len(world.files() - {"lock"}) == 2 * killed, "a socket and a log per killed server"
    (world.folder / "crashes.log").write_bytes(b"x" * 300 * 1024)

    survivor = world.thread("seat-new")
    survivor.open()
    _serving(world, survivor)

    (socket_name,) = world.sockets()
    assert world.files() == {"lock", "crashes.log", socket_name, socket_name[:-5] + ".log"}
    assert (world.folder / "crashes.log").stat().st_size <= 256 * 1024


def test_a_thread_started_after_a_build_change_gets_a_server_of_the_new_build(
    world: SeatWorld,
) -> None:
    build = world.build_copy()
    forwarder, source = build / "mcp" / "seat" / "forwarder.py", str(build.parent)
    earlier = world.thread("seat-a", forwarder=forwarder, PYTHONPATH=source)
    earlier.open()
    before = earlier.server_info()
    world.note_server(before["serving"]["pid"])

    with (build / "errors.py").open("a", encoding="utf-8") as changed:
        changed.write("\n# a change of the installed source\n")
    # The same command as before: a definition saved before the change starts this very file.
    later = world.thread("seat-a", forwarder=forwarder, PYTHONPATH=source)
    later.open()
    after = later.server_info()
    world.note_server(after["serving"]["pid"])

    assert after["serving"]["pid"] != before["serving"]["pid"]
    assert after["servingBuild"]["sourceDigest"] != before["servingBuild"]["sourceDigest"]
    # The seat has two servers for a time, one per build; the earlier thread keeps its own.
    assert earlier.server_info()["serving"]["pid"] == before["serving"]["pid"]
    first, second = world.sockets()
    assert first.split(".")[0] == second.split(".")[0], "one seat"
    assert first.split(".")[1] != second.split(".")[1], "two builds"
    assert sorted(record["role"] for record in world.records()) == ["mcp-seat", "mcp-seat"]
    # The list counts both, one stale; its record names both and says of the earlier one what
    # brings its threads to the new build.
    info = later.server_info()
    assert info["runningServers"]["roles"] == {"mcp-seat": 2}
    assert info["runningServers"]["staleCount"] == 1
    whole = json.loads(Path(info["log"]).read_text(encoding="utf-8"))["runningServers"]
    listed = {server["pid"]: server for server in whole}
    assert listed[after["serving"]["pid"]]["currentness"]["state"] == "current"
    earlier_server = listed[before["serving"]["pid"]]
    assert (earlier_server["role"], earlier_server["currentness"]["state"]) == ("mcp-seat", "stale")
    assert earlier_server["currentness"]["remedy"].startswith(
        "Reconnect the tool server in this seat's threads, or reload the seat."
    )


def test_a_thread_of_the_earlier_build_that_loses_its_server_moves_and_says_so(
    world: SeatWorld,
) -> None:
    build = world.build_copy()
    forwarder, source = build / "mcp" / "seat" / "forwarder.py", str(build.parent)
    thread = world.thread("seat-a", forwarder=forwarder, PYTHONPATH=source)
    thread.open()
    before = thread.server_info()
    lost = world.note_server(before["serving"]["pid"])
    with (build / "errors.py").open("a", encoding="utf-8") as changed:
        changed.write("\n# a change of the installed source\n")
    in_flight = _a_call_in_flight_then_the_server_dies(thread, lost)

    answer = thread.answer(in_flight)
    after = thread.server_info()
    world.note_server(after["serving"]["pid"])

    installed = after["servingBuild"]["sourceDigest"]
    assert installed != before["servingBuild"]["sourceDigest"]
    assert answer["error"]["code"] == SERVER_RESTARTED
    assert f"another build ({installed})" in answer["error"]["message"]
    assert "outcome is not known" in answer["error"]["message"]
    # The harness is told that the tools may have changed, before the lost call's answer.
    told = thread.frame()
    assert told == {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
    (line,) = world.serving_lines()
    assert line["build"] == installed
    assert before["servingBuild"]["sourceDigest"] in line["reason"]
    assert "moved to this build" in line["reason"]


def test_a_thread_whose_new_server_speaks_another_protocol_is_told_to_reload_the_seat(
    world: SeatWorld,
) -> None:
    thread = world.thread("seat-a")
    thread.open()
    lost = _serving(world, thread)["pid"]
    (socket_name,) = world.sockets()
    os.kill(lost, signal.SIGKILL)
    world.wait_gone(lost, "the killed server to be gone")
    # A server of a later build stands on the seat's socket and greets with its own protocol.
    (world.folder / socket_name).unlink()
    other = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    other.bind(str(world.folder / socket_name))
    other.listen()
    joined: list[socket.socket] = []

    def greet() -> None:
        with contextlib.suppress(OSError):
            while True:
                connection, _ = other.accept()
                joined.append(connection)
                connection.sendall(b'AR-SEAT-SERVER {"protocol":99,"digest":"x","pid":1}\n')

    threading.Thread(target=greet, daemon=True).start()
    try:
        first = thread.call("server_info")
        second = thread.call("server_info")
    finally:
        other.close()
        for connection in joined:
            connection.close()

    for answer in (first, second):
        assert answer["error"]["code"] == RELOAD_SEAT
        assert "Reload the seat" in answer["error"]["message"]
        assert "was not sent" in answer["error"]["message"]
    assert len(joined) == 1, "the second call did not try the server it cannot talk to again"


def test_a_thread_stays_when_its_new_server_fails_and_says_its_move_at_the_call_that_succeeds(
    world: SeatWorld,
) -> None:
    build = world.build_copy()
    forwarder, source = build / "mcp" / "seat" / "forwarder.py", str(build.parent)
    thread = world.thread("seat-a", forwarder=forwarder, PYTHONPATH=source)
    thread.open()
    before = thread.server_info()
    lost = world.note_server(before["serving"]["pid"])
    with (build / "errors.py").open("a", encoding="utf-8") as changed:
        changed.write("\n# a change of the installed source\n")
    os.kill(lost, signal.SIGKILL)
    world.wait_gone(lost, "the killed server to be gone")
    # On the socket of the installed build stands a server that greets its first thread and is
    # gone before that thread has named itself, and that is no seat server for the next.
    installed = source_digest.runtime_source_digest(build)
    assert installed is not None
    path = place.socket_path(str(world.folder), "seat-a", str(world.settings), installed)
    failing = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    failing.bind(path)
    failing.listen()
    joined: list[socket.socket] = []

    def fail() -> None:
        with contextlib.suppress(OSError):
            while True:
                connection, _ = failing.accept()
                joined.append(connection)
                if len(joined) == 1:
                    # What the forwarder sends after the greeting meets a closed side.
                    connection.shutdown(socket.SHUT_RD)
                    connection.sendall(wire.greeting(installed, os.getpid()))
                else:
                    connection.sendall(b"not a seat server\n")

    threading.Thread(target=fail, daemon=True).start()
    try:
        refused = thread.call("server_info")
    finally:
        failing.close()
        for connection in joined:
            connection.close()
    os.unlink(path)

    assert refused["error"]["code"] == SERVER_UNREACHABLE
    assert "is not a seat server" in refused["error"]["message"]
    assert "was not sent" in refused["error"]["message"]
    assert len(joined) == 2, "the thread looked again after the server that left at its greeting"
    assert thread.process.poll() is None, "the forwarder left its harness"

    # The next call makes a new attempt, and the move it brings is said as if it were the first.
    after = thread.server_info()
    world.note_server(after["serving"]["pid"])

    assert after["servingBuild"]["sourceDigest"] == installed
    told = thread.frame(HANG_GUARD_SECONDS)
    assert told == {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
    (line,) = world.serving_lines()
    assert line["build"] == installed
    assert before["servingBuild"]["sourceDigest"] in line["reason"]
    assert "moved to this build" in line["reason"]


def test_forwarder_writes_refreshes_and_cleans_binding_record_while_seat_server_marks_detached(
    world: SeatWorld,
) -> None:
    agent_id = "3b7c1d2e-5f4a-4c6b-9d8e-0a1b2c3d4e5f"
    request_id = "9f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
    agent_binding = AgentBinding(
        agent_id=agent_id,
        role="worker",
        request_id=request_id,
        report_path=str(world.root / "report.md"),
        master_ref=TaskDocumentRef(repository="repo-a", path="m/task.json"),
        task_ref=TaskDocumentRef(repository="repo-a", path="m/leaf.json"),
    )
    bindings_dir = world.root / "ar-coordination" / "runtime" / "server-bindings"
    thread = Thread(
        world.command(
            agent_id,
            *world.entry_with_idle(FORWARDER, 2.0),
            "--test-total-seconds",
            str(LONG_TOTAL),
        ),
        world.environment(**agent_binding.environment()),
    )
    world.threads.append(thread)
    thread.open()
    first_server = _serving(world, thread)["pid"]
    forwarder_pid = thread.process.pid
    fwd_file = bindings_dir / f"{forwarder_pid}.json"
    srv_file = bindings_dir / f"{first_server}.json"

    wait_until(fwd_file.is_file, "the forwarder binding record to be written")
    wait_until(srv_file.is_file, "the detached seat server binding record to be written")
    fwd_record = ServerBindingRecord.model_validate_json(fwd_file.read_text(encoding="utf-8"))
    srv_record = ServerBindingRecord.model_validate_json(srv_file.read_text(encoding="utf-8"))
    assert fwd_record.pid == forwarder_pid
    assert fwd_record.parentPid == os.getpid()
    assert fwd_record.detached is False
    assert fwd_record.bindingState == "bound"
    assert fwd_record.binding is not None
    assert (fwd_record.binding.agentId, fwd_record.binding.requestId, fwd_record.binding.role) == (
        agent_id,
        request_id,
        "worker",
    )
    assert srv_record.pid == first_server
    assert srv_record.detached is True
    assert srv_record.bindingState == "bound"
    assert srv_record.binding == fwd_record.binding

    # Killing the seat server and calling again refreshes the forwarder binding record.
    first_started_at = fwd_record.startedAt
    os.kill(first_server, signal.SIGKILL)
    world.wait_gone(first_server, "the killed seat server to be gone")
    second_server = _serving(world, thread)["pid"]
    assert second_server != first_server
    refreshed = ServerBindingRecord.model_validate_json(fwd_file.read_text(encoding="utf-8"))
    assert refreshed.pid == forwarder_pid
    assert refreshed.detached is False
    assert refreshed.startedAt != first_started_at
    assert refreshed.binding == fwd_record.binding

    assert thread.close() == 0
    wait_until(lambda: not fwd_file.exists(), "the forwarder binding record to be removed on exit")
