"""A thread whose seat's server cannot be joined or started, as real processes.

The order at a forwarder's start: join the seat's server; if none answers, start one and join it;
if that fails, the forwarder's process becomes the full tool server on its own streams (the
fallback). A failure that is known falls back at once, a step that does not end falls back when
the forwarder's total time is over, and where the full server cannot run either the thread ends
as a failed tool server.

Each case starts the forwarder command a harness would start and speaks the tool protocol to it.
Only a case about the total gives a short one; every other thread has a long one, so a slow
machine brings no fallback that a case does not expect.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import select
import signal
import socket
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from types import ModuleType

import pytest
from agents_remember_test_support.testing.waits import wait_until
from seat_forwarder_support import (
    BOUND_SECONDS,
    FORWARDER,
    LONG_TOTAL,
    SeatWorld,
    Thread,
    alive,
    command_of,
    reaped,
    state_of,
    threads_of,
)

# Long beside what a forwarder does before its first connection (it loads four small files and
# reads the build's identity in a process of its own, some 0.1 s), so that in a case about one
# step only that step meets the deadline.
SHORT_TOTAL = 3.0
# A thread's total in the case of the child between the forwarder and its reader: long beside a
# fork, short beside the bound.
MIDDLE_TOTAL = 2.0
# The fallback's reason when that child stays past the deadline before it starts the reader.
READER_LATE = "the build's reader could not be started within the time"

# Starts the command that follows it with the end of children as its first argument names, SIG_DFL
# or SIG_IGN: as the process of a harness may leave it to the forwarder it starts.
INHERITING = (
    "import os, signal, sys; signal.signal(signal.SIGCHLD, getattr(signal, sys.argv[1])); "
    "os.execv(sys.argv[2], sys.argv[2:])"
)

# The interpreter that the fallback's exec starts (after a first line naming the real one): what
# the forwarder's process has as the new program begins goes to the file's own name with .json,
# and the process then becomes the real interpreter, with the same arguments.
NOTING_INTERPRETER = """\
import json
import os
import signal
import sys
import time

at, me = time.monotonic(), os.getpid()
with open("/proc/self/status") as status:
    masks = dict(line.split(":", 1) for line in status if line.startswith(("SigIgn", "SigCgt")))
bit = 1 << (signal.SIGCHLD - 1)
ignored, handled = (int(masks[name], 16) & bit for name in ("SigIgn", "SigCgt"))
with open(f"/proc/self/task/{me}/children") as listed:
    children = [int(pid) for pid in listed.read().split()]
states = []
for child in children:
    with open(f"/proc/{child}/stat") as stat:
        fields = stat.read().rsplit(")", 1)[1].split()
    states.append([child, fields[0], int(fields[1])])
sigchld = "ignored" if ignored else "handled" if handled else "default"
with open(sys.argv[0] + ".part", "w") as noted:
    json.dump({"pid": me, "at": at, "sigchld": sigchld, "children": states}, noted)
os.rename(sys.argv[0] + ".part", sys.argv[0] + ".json")
os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
"""

Spoiler = Callable[[SeatWorld], AbstractContextManager[object]]


@pytest.fixture
def world() -> Iterator[SeatWorld]:
    made = SeatWorld()
    try:
        yield made
    finally:
        made.close()


def _fell_back(world: SeatWorld, thread: Thread) -> str:
    serving = thread.server_info()["serving"]
    assert serving["way"] == "fallback", serving
    assert serving["pid"] == thread.process.pid
    assert [line["reason"] for line in world.serving_lines()] == [serving["reason"]]
    return serving["reason"]


def _only(change: Callable[[SeatWorld], object]) -> Spoiler:
    """A change of the world that holds nothing while the thread starts."""

    def spoil(world: SeatWorld) -> AbstractContextManager[object]:
        change(world)
        return contextlib.nullcontext()

    return spoil


def _listener(world: SeatWorld, backlog: int = 8) -> socket.socket:
    """On the path of the seat's socket: a listener of the test's that never takes a connection."""

    listening = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listening.bind(world.socket_path("seat-a"))
    listening.listen(backlog)
    return listening


def _socket_that_takes_nobody(world: SeatWorld) -> socket.socket:
    """A listener on the seat's socket whose file this user may not connect to."""

    listening = _listener(world)
    os.chmod(world.socket_path("seat-a"), 0)
    return listening


def _queue_that_stays_full(world: SeatWorld) -> contextlib.ExitStack:
    """A listener on the seat's socket whose queue is full: no connection to it can be made."""

    held = contextlib.ExitStack()
    held.enter_context(_listener(world, backlog=0))
    waiting = held.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
    waiting.connect(world.socket_path("seat-a"))
    return held


def _forwarder_module() -> ModuleType:
    """The forwarder's file loaded into this process, for the times it states."""

    spec = importlib.util.spec_from_file_location("_ar_seat_forwarder_times", FORWARDER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_folder_open_to_other_users_is_not_used_and_each_thread_falls_back(
    world: SeatWorld,
) -> None:
    world.folder.chmod(0o750)
    threads = [world.thread("seat-a") for _ in range(3)]
    for thread in threads:
        thread.open()
    pids = sorted(thread.process.pid for thread in threads)

    reasons: set[str] = set()
    for thread in threads:
        info = thread.server_info()
        serving = info["serving"]
        reasons.add(serving["reason"])
        assert info["transport"] == "stdio"
        assert serving["way"] == "fallback"
        assert serving["pid"] == thread.process.pid, "the forwarder's process became the server"
        assert "open to other users" in serving["reason"]
        # The list of running servers shows one server per thread that fell back.
        assert info["runningServers"]["roles"] == {"mcp-fallback": len(pids)}
        listed = [(server["role"], server["pid"]) for server in info["runningServers"]["recent"]]
        assert sorted(listed) == [("mcp-fallback", pid) for pid in pids]
    assert world.sockets() == []
    assert [record["role"] for record in world.records()] == ["mcp-fallback"] * 3
    lines = world.serving_lines()
    assert sorted((line["way"], line["seat"], line["pid"]) for line in lines) == [
        ("fallback", "seat-a", pid) for pid in pids
    ]
    assert {line["reason"] for line in lines} == reasons


def test_a_thread_whose_settings_cannot_be_read_fails_cleanly(world: SeatWorld) -> None:
    world.settings.unlink()
    thread = world.thread("seat-a")

    assert thread.ended() != 0
    assert "settings" in thread.errors().lower() or "config" in thread.errors().lower()
    # The two servers it started first read the same settings, said so in their logs and ended
    # by themselves, without a socket that a later thread would take for a live server.
    wait_until(lambda: not world.seat_servers(), "the seat's failed servers to end")
    said = "".join(log.read_text() for log in world.folder.glob("*.log"))
    assert said.count("seat server:") == 2
    assert world.sockets() == []


def test_a_thread_whose_interpreter_cannot_be_started_ends_at_once_with_both_causes(
    world: SeatWorld,
) -> None:
    thread = world.thread("seat-a", interpreter=world.root / "no-interpreter")

    # Within the time of an answer, far below the thread's total: no step waited for it.
    assert thread.ended() == 1
    errors = thread.errors()
    assert "the seat's server ended before it listened" in errors
    assert "the full tool server could not be started either" in errors
    assert world.serving_lines() == []


@pytest.mark.parametrize(
    ("spoil", "said"),
    [
        # The server's own last line names the cause.
        (
            _only(lambda world: world.servers_do_not_come_up("ends-at-once")),
            ("ended before it listened", "this server cannot run"),
        ),
        (_only(lambda world: (world.folder / "lock").mkdir()), ("lock cannot be opened",)),
        (_socket_that_takes_nobody, ("socket cannot be joined", "Permission denied")),
    ],
    ids=[
        "its entry ends at once",
        "the folder's lock cannot be opened",
        "its socket takes no connection",
    ],
)
def test_a_server_that_cannot_be_reached_or_started_makes_the_thread_fall_back_at_once(
    world: SeatWorld, spoil: Spoiler, said: tuple[str, ...]
) -> None:
    with spoil(world):
        # The thread's total is long: the fallback does not wait for it when the failure is known.
        thread = world.thread("seat-a")
        thread.open()
        reason = _fell_back(world, thread)

    for text in said:
        assert text in reason


@pytest.mark.parametrize(
    ("spoil", "total", "waits", "said"),
    [
        (
            _queue_that_stays_full,
            SHORT_TOTAL,
            SHORT_TOTAL,
            "no server of this seat could be joined within the time",
        ),
        (_listener, SHORT_TOTAL, SHORT_TOTAL, "the seat's server did not greet within the time"),
        (
            SeatWorld.lock_held,
            SHORT_TOTAL,
            SHORT_TOTAL,
            "the socket folder's lock was not free within the time",
        ),
        # A started server has its own time to listen inside the total.
        (
            _only(lambda world: world.servers_do_not_come_up("never-listens")),
            LONG_TOTAL,
            5.0,
            "the seat's server did not listen within the time",
        ),
    ],
    ids=[
        "its socket's queue stays full",
        "its server never greets",
        "the folder's lock is never free",
        "the server it started never listens",
    ],
)
def test_a_step_that_does_not_end_makes_the_thread_fall_back_when_its_time_is_over(
    world: SeatWorld, spoil: Spoiler, total: float, waits: float, said: str
) -> None:
    with spoil(world):
        started = time.monotonic()
        thread = world.thread("seat-a", total=total)
        thread.open()
        waited = time.monotonic() - started
        reason = _fell_back(world, thread)

    assert reason == said
    # The forwarder's clock starts after this case's: its fallback cannot have come earlier.
    assert waited >= waits
    # The cases change the deadline; outside them a forwarder has these times.
    forwarder = _forwarder_module()
    assert (forwarder.DEADLINE_SECONDS, forwarder.BIND_SECONDS) == (14.5, 5.0)


def test_a_build_read_that_never_returns_is_left_at_the_deadline_with_none_of_the_harness_streams(
    world: SeatWorld,
) -> None:
    world.reads_can_hang()
    world.reads_hang.touch()
    started = time.monotonic()
    # The product's own deadline: the case holds the fallback to the bound itself.
    thread = world.thread("seat-a", total=None)
    pid = thread.process.pid
    reader, kept = world.stuck_reader()
    # The forwarder waits for its reader's answer with one thread: no other was there at the fork.
    assert str(world.launcher) in command_of(pid)
    assert threads_of(pid) == 1

    wait_until(lambda: "--fallback-reason" in command_of(pid), "the forwarder to fall back")
    fell_back = time.monotonic() - started
    thread.open()

    assert _fell_back(world, thread) == "the build's source was not read within the time"
    # The forwarder's clock starts after this case's, so this is longer than its own wait.
    assert fell_back <= BOUND_SECONDS
    world.wait_gone(reader, "the stuck reader to be ended")
    assert world.sockets() == [], "no server was joined or started"
    # The harness ends its tool server. (A full server's last log lines can wait on the error
    # stream, which this case's harness does not read, so it is ended rather than closed.)
    thread.process.kill()
    thread.process.wait()
    thread.output_ends()
    # The child the reader left holds all the reader held, and the harness's output still ended.
    assert alive(kept)


@pytest.mark.parametrize(
    ("end", "inherited"),
    [("at once", "SIG_DFL"), ("late", "SIG_DFL"), ("late", "SIG_IGN")],
    ids=[
        "its end at once",
        "its end late, the end of children inherited at its default",
        "its end late, the end of children inherited ignored",
    ],
)
def test_the_fallback_serves_by_the_deadline_with_the_child_between_ended_or_left_to_it(
    world: SeatWorld, end: str, inherited: str
) -> None:
    middle = world.root / "middle"
    interpreter = world.root / "noting-interpreter"
    interpreter.write_text(f"#!{sys.executable} -I\n{NOTING_INTERPRETER}", encoding="utf-8")
    interpreter.chmod(0o755)
    began = time.monotonic()
    # The child between stays before it starts the reader. Late, it is stuck in the kernel, where
    # the kill takes it only when the call returns: once this case releases it, which it does only
    # after it has seen the fallback's exec. A wait that blocks would return only then.
    release = Path(f"{middle}.release")
    os.mkfifo(release)
    middle.write_text("killable" if end == "at once" else "stuck", encoding="utf-8")
    arguments = ["--test-total-seconds", str(MIDDLE_TOTAL), "--test-interpreter", str(interpreter)]
    command = world.command("seat-a", *arguments, "--test-middle-stays", str(middle))
    thread = Thread(
        [sys.executable, "-I", "-S", "-c", INHERITING, inherited, *command], world.environment()
    )
    world.threads.append(thread)
    pid = thread.process.pid
    noted = Path(f"{interpreter}.json")
    try:
        wait_until(
            lambda: noted.exists() or thread.process.poll() is not None, "the fallback's exec"
        )
        child, ids = _child_between(thread, middle)
        assert noted.exists(), f"the forwarder made no exec: {thread.errors()}"
        at_exec = json.loads(noted.read_text())

        # The fallback's program began in the forwarder's process, at its deadline and not before,
        # with the end of children as the forwarder inherited it. (The forwarder's clock starts
        # after this case's, and its kill comes a little before its deadline, never half a
        # second.) The child between was ended by its id once.
        assert at_exec["pid"] == pid
        assert at_exec["at"] - began >= MIDDLE_TOTAL - 0.5
        assert at_exec["sigchld"] == {"SIG_DFL": "default", "SIG_IGN": "ignored"}[inherited]
        assert [line[1:] for line in ids if line[0] == "kill"] == [
            [str(child), str(signal.SIGKILL)]
        ]
        if end == "at once":
            # Its kill took it before the deadline: it was reaped, and the program has no child.
            assert at_exec["children"] == []
            thread.open()
            assert _fell_back(world, thread) == READER_LATE
            return
        # Its kill left it: the program's one child, still held by this case. The exec came before
        # its end could, which a wait that blocks would have held until that end.
        assert at_exec["children"] == [[child, "S", pid]]
        pidfd = os.pidfd_open(child)
        try:
            assert (state_of(child), reaped(pidfd)) == (("S", pid), False), "not the child left"
            assert not select.select([pidfd], [], [], 0)[0], "the child left ended unreleased"
            _release(release)
            wait_until(lambda: select.select([pidfd], [], [], 0)[0], "the released child's end")
            _served_after_its_end(world, thread, child, pidfd, inherited)
        finally:
            os.close(pidfd)
    finally:
        # A case that failed first leaves no child between waiting for its word.
        with contextlib.suppress(OSError):  # none waits on it any more: nothing to release
            _release(release)


def _release(release: Path) -> None:
    """Let the child between that waits on the FIFO ``release`` end: open it to write, and close."""

    os.close(os.open(release, os.O_WRONLY | os.O_NONBLOCK))


def _child_between(thread: Thread, middle: Path) -> tuple[int, list[list[str]]]:
    """The child between that stays, and what the forwarder noted, once the test's hook is proven.

    The hook has its place where the forwarder forked one child and that child stays. A failure
    here is a hook without its place in this forwarder, not the forwarder's behaviour.
    """

    ready = Path(f"{middle}.ready")
    listed = Path(f"{middle}.ids")
    assert ready.exists(), f"no place for the test's hook: {thread.errors()}"
    ids = [line.split() for line in listed.read_text().splitlines()] if listed.exists() else []
    forked = [int(line[1]) for line in ids if line[0] == "fork"]
    stays = [[int(part) for part in line[1:]] for line in ids if line[0] == "stays"]
    assert len(forked) == 1, f"no place for the test's hook: the forwarder forked {forked}"
    assert stays == [[forked[0], thread.process.pid]], f"no place for the test's hook: {ids}"
    return forked[0], ids


def _served_after_its_end(
    world: SeatWorld, thread: Thread, child: int, pidfd: int, inherited: str
) -> None:
    """After the end of the child left at the exec, the fallback serves and never waits for it.

    Inherited ignored, the system reaps the child at its end. Inherited at its default, it stays a
    zombie of the fallback's process until that process ends, and is reaped once it is gone. The
    fallback is asked once: a full server's first call logs a report to the error stream, which
    this harness does not read, and a long one stays in its pipe and holds the server's next log.
    """

    pid = thread.process.pid
    if inherited == "SIG_IGN":
        wait_until(lambda: reaped(pidfd), "the system to reap the child left")
    else:
        assert (state_of(child), reaped(pidfd)) == (("Z", pid), False)
    thread.open()
    assert _fell_back(world, thread) == READER_LATE
    if inherited == "SIG_IGN":
        return
    assert (state_of(child), reaped(pidfd)) == (("Z", pid), False)
    # The harness ends its tool server. (A full server's last log lines can wait on the error
    # stream, which this case's harness does not read, so it is ended rather than closed.)
    thread.process.kill()
    thread.process.wait()
    wait_until(lambda: reaped(pidfd), "the child left to be reaped once the fallback is gone")


def test_a_server_that_leaves_before_its_greeting_gets_one_more_round(world: SeatWorld) -> None:
    world.servers_do_not_come_up("leaves-before-greeting")
    thread = world.thread("seat-a")
    thread.open()

    reason = _fell_back(world, thread)

    assert "ended before it greeted, twice" in reason
    started = [path.read_text().split() for path in world.folder.glob("*.pids")]
    assert [len(pids) for pids in started] == [2], "two servers were started, not more"
    # What the first one wrote is kept, though the second was started at once after it.
    assert "left before the greeting" in (world.folder / "crashes.log").read_text()


def test_a_server_of_another_forwarder_protocol_is_not_joined(world: SeatWorld) -> None:
    world.servers_do_not_come_up("other-protocol")
    thread = world.thread("seat-a")
    thread.open()

    assert "forwarder protocol 99" in _fell_back(world, thread)
