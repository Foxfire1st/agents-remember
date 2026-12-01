"""The build's identity, read by a process that the forwarder never waits for past its deadline.

A read of the build's files can hang, and neither a thread nor a signal takes a process out of
every hanging read. The forwarder reads the build in a reader process of its own, reads the
reader's answer for the time that is left, and at the deadline ends the reader and goes on: to
the fallback at a thread's start, to the call's error in mid-session. The reader is signalled
only through a pidfd proven to name it, taken while the child between the two keeps the reader's
id, and it keeps no descriptor it inherited but its answer's. Each case runs
the forwarder's start or a call's attempt in this process with a short time and the real clock;
the read in the reader is the case's.
"""

from __future__ import annotations

import contextlib
import errno
import importlib.util
import json
import os
import resource
import select
import shutil
import signal
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from agents_remember_test_support.testing.waits import HANG_GUARD_SECONDS, wait_until
from seat_forwarder_support import FORWARDER, alive, command_of, reaped, state_of

DIGEST = "sha256:" + "0123456789abcdef" * 4
# Short beside a thread's 15 s, long beside a reader's start: a fork, some milliseconds.
SECONDS = 1.0
# A soft limit on descriptors that this process lowers for a case: above every descriptor it uses,
# below one it made before.
LOWERED_LIMIT = 256
NOT_READ = "the build's source was not read within the time"
CALL = b'{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{}}'


def _forwarder_in(
    monkeypatch: pytest.MonkeyPatch, folder: Path, seconds: float, *, servers: bool = False
) -> ModuleType:
    """The forwarder with ``seconds`` for a start and for a call's attempt, its places in ``folder``.

    No server is reached unless ``servers``: joining or starting one is refused, as a server that
    is not there.
    """

    spec = importlib.util.spec_from_file_location("_ar_seat_forwarder_reader_test", FORWARDER)
    assert spec is not None and spec.loader is not None
    forwarder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(forwarder)
    monkeypatch.setattr(forwarder, "DEADLINE_SECONDS", seconds)
    monkeypatch.setattr(forwarder.place, "runtime_parent", lambda uid: str(folder / "none"))
    monkeypatch.setattr(
        forwarder.place, "folder_candidates", lambda uid: (str(folder / "none" / "ar"), str(folder))
    )

    def no_server(*_arguments: object) -> None:
        raise forwarder.NoServer("a server was looked for with the build's identity")

    if not servers:
        monkeypatch.setattr(forwarder, "open_link", no_server)
    return forwarder


def _where_it_leads(
    monkeypatch: pytest.MonkeyPatch, forwarder: ModuleType, folder: Path, path: str
) -> tuple[float, str]:
    """How long ``path`` took and what it said: a thread's start, or a call's attempt."""

    options = {"--seat": "seat-a", "--config": str(folder / "s.json")}
    if path == "start":
        fell_back: list[tuple[float, str]] = []
        monkeypatch.setattr(
            forwarder,
            "fall_back",
            lambda _seat, reason: fell_back.append((time.monotonic(), reason)) or 1,
        )
        monkeypatch.setattr(forwarder, "STARTED", time.monotonic())
        assert forwarder.main([part for pair in options.items() for part in pair]) == 1
        ((at, reason),) = fell_back
        return at - forwarder.STARTED, reason
    session = forwarder.Session(forwarder.Seat(options), None, b"")
    began = time.monotonic()
    session.harness_frame(CALL)
    took = time.monotonic() - began
    (answer,) = [json.loads(line) for line in bytes(session.to_harness).splitlines()]
    assert answer["error"]["code"] == forwarder.wire.ERROR_SERVER_UNREACHABLE
    return took, answer["error"]["message"]


def _pending_read(noted: Path, returned: Path, released: Path | None) -> Callable[..., str]:
    """A read of the build that stays pending until the case makes ``released``, or never.

    It notes its process's id first, and that it returned last. With ``None``, or a release that
    never comes, it ends only at the case's hang guard, unreturned.
    """

    def read(_root: str, _deadline: float) -> str:
        noted.write_text(str(os.getpid()))
        guard = time.monotonic() + HANG_GUARD_SECONDS
        while released is None or not released.exists():
            if time.monotonic() >= guard:
                raise OSError("the read ended at the case's hang guard")
            time.sleep(0.01)
        returned.touch()
        return DIGEST

    return read


def _end_stuck_reader(noted: Path) -> None:
    """End the reader that ``noted`` its id, a fork of this process, if it is still there."""

    with contextlib.suppress(FileNotFoundError, ValueError):
        reader = int(noted.read_text())
        if alive(reader) and command_of(reader) == command_of(os.getpid()):
            os.kill(reader, signal.SIGKILL)


@pytest.mark.parametrize("path", ["start", "call"])
@pytest.mark.parametrize(
    "ends", ["late", "never"], ids=["ends once released after the outcome", "never ends"]
)
def test_a_build_read_that_ends_late_or_never_is_not_waited_for(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, path: str, ends: str
) -> None:
    forwarder = _forwarder_in(monkeypatch, tmp_path, SECONDS)
    noted, returned = tmp_path / "reader", tmp_path / "returned"
    released = tmp_path / "released" if ends == "late" else None
    monkeypatch.setattr(
        forwarder.source_digest, "runtime_source_digest", _pending_read(noted, returned, released)
    )

    try:
        took, said = _where_it_leads(monkeypatch, forwarder, tmp_path, path)

        # The fallback or the call's error comes at the deadline and not before, from no identity:
        # nothing is joined. The read was still pending: it can return only once released.
        assert NOT_READ in said
        assert took >= SECONDS
        assert not returned.exists(), "the read returned before the outcome"
    finally:
        if released is not None:
            released.touch()
    reader = int(noted.read_text())
    assert reader != os.getpid(), "the build was read in the forwarder's own process"
    wait_until(lambda: not alive(reader), "the reader to be ended")
    # Ended at the deadline: what it would have read, even once released, is never answered.
    assert not returned.exists()


@pytest.mark.parametrize(
    "listing", ["/proc/self/fd", "/dev/fd"], ids=["Linux: /proc/self/fd", "macOS: /dev/fd"]
)
def test_the_reader_holds_only_its_answer_and_is_no_child_of_the_forwarder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, listing: str
) -> None:
    forwarder = _forwarder_in(monkeypatch, tmp_path, SECONDS)
    found_at = tmp_path / "held.json"

    def read(_root: str, _deadline: float) -> str:
        held = {}
        for number in os.listdir("/proc/self/fd"):
            with contextlib.suppress(OSError):  # the listing's own descriptor, closed by now
                held[number] = os.readlink(f"/proc/self/fd/{number}")
        found_at.write_text(json.dumps({"pid": os.getpid(), "held": held}))
        time.sleep(HANG_GUARD_SECONDS)  # stuck, with all it holds
        raise OSError("the read ended at the case's hang guard")

    monkeypatch.setattr(forwarder.source_digest, "runtime_source_digest", read)
    forked: list[int] = []

    class _Forks:
        """The forwarder's ``os`` with each child it forks noted.

        With ``/dev/fd`` it is a system whose only listing of a process's descriptors is /dev/fd,
        as macOS: Linux's own /dev/fd stands in for it.
        """

        def fork(self) -> int:
            child = os.fork()
            forked.append(child)
            return child

        def listdir(self, path: str) -> list[str]:
            if path == "/proc/self/fd" and listing == "/dev/fd":
                raise FileNotFoundError(errno.ENOENT, "No such file or directory", path)
            return os.listdir(path)

        def __getattr__(self, name: str) -> Any:
            return getattr(os, name)

    monkeypatch.setattr(forwarder.children, "os", _Forks())
    seat = forwarder.Seat({"--seat": "seat-a", "--config": str(tmp_path / "s.json")})
    # The forwarder holds the seat's lock while it reads, and the harness's streams. A copy of the
    # lock's descriptor lies above the soft limit, lowered after the copy was made: a close up to
    # the limit would leave it to the reader.
    lock = forwarder.place.open_lock(str(tmp_path))
    above = os.dup2(lock, LOWERED_LIMIT + 64)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (LOWERED_LIMIT, hard))
    try:
        assert forwarder.place.try_lock(lock)
        with pytest.raises(forwarder.NoServer, match=NOT_READ):
            seat.locate(time.monotonic() + SECONDS)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        os.close(above)
        os.close(lock)

    found = json.loads(found_at.read_text())
    held = {int(number): target for number, target in found["held"].items()}
    # Its three streams are the null device; else it holds the pipe it answers through, and
    # nothing above the limit either.
    assert {number: held.pop(number, None) for number in (0, 1, 2)} == dict.fromkeys(
        (0, 1, 2), os.devnull
    )
    assert above not in held, "the reader kept a descriptor above the lowered limit"
    assert [target.split(":")[0] for target in held.values()] == ["pipe"]
    # The child between the two left on the forwarder's byte and was reaped: no zombie of it is
    # left. The reader is no child of the forwarder, which never waits for it, and it was ended at
    # the deadline, through the pidfd taken as its id arrived.
    (middle,) = forked
    for child in (middle, found["pid"]):
        with pytest.raises(ChildProcessError):
            os.waitpid(child, os.WNOHANG)
    wait_until(lambda: not alive(found["pid"]), "the stuck reader to be ended")


class _Watched:
    """The forwarder's ``os``, with what the forwarder does through it noted in its own process.

    Each child it forks and reaps, each byte it sends the child between and each signal by an id.
    ``replaced`` stands in for names of ``os``; ``None`` for a name the system lacks.
    """

    def __init__(self, **replaced: Any) -> None:
        self.replaced = replaced
        self.forked: list[int] = []
        self.reaped: list[tuple[int, float]] = []
        self.told: list[tuple[bytes, float]] = []
        self.by_id: list[tuple[int, int]] = []

    def fork(self) -> int:
        child = self.replaced.get("fork", os.fork)()
        self.forked.append(child)
        return child

    def waitpid(self, pid: int, options: int) -> tuple[int, int]:
        found = self.replaced.get("waitpid", os.waitpid)(pid, options)
        if found[0]:
            self.reaped.append((found[0], time.monotonic()))
        return found

    def write(self, descriptor: int, data: bytes) -> int:
        self.told.append((bytes(data), time.monotonic()))
        return self.replaced.get("write", os.write)(descriptor, data)

    def kill(self, pid: int, number: int) -> None:
        self.by_id.append((pid, number))
        self.replaced.get("kill", os.kill)(pid, number)

    def __getattr__(self, name: str) -> Any:
        if name not in self.replaced:
            return getattr(os, name)
        if self.replaced[name] is None:
            raise AttributeError(name)
        return self.replaced[name]


class _Signals:
    """The forwarder's ``signal``: each signal through a pidfd noted, and sent only where ``sends``.

    A case whose pidfd might name another process sends none.
    """

    def __init__(self, sends: bool) -> None:
        self.sends = sends
        self.through_pidfd: list[int] = []

    def pidfd_send_signal(self, pidfd: int, number: int) -> None:
        self.through_pidfd.append(number)
        if self.sends:
            signal.pidfd_send_signal(pidfd, number)

    def __getattr__(self, name: str) -> Any:
        return getattr(signal, name)


def _left_on_its_byte(watched: _Watched, byte: bytes) -> None:
    """The child between was sent ``byte`` once, left at once and was reaped: no signal ended it."""

    (middle,) = watched.forked
    ((told, told_at),) = watched.told
    ((left, reaped_at),) = watched.reaped
    assert (told, left) == (byte, middle)
    assert reaped_at - told_at < SECONDS / 2, "the child between stayed after its byte"
    assert watched.by_id == [], "a signal was sent by a process id"


@pytest.mark.parametrize(
    "pidfds", ["taken", "none", "refused"], ids=["a pidfd", "no pidfds (macOS)", "a pidfd refused"]
)
def test_the_reader_is_signalled_through_its_pidfd_and_without_one_not_at_all(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pidfds: str
) -> None:
    forwarder = _forwarder_in(monkeypatch, tmp_path, SECONDS)
    noted = tmp_path / "reader"
    monkeypatch.setattr(
        forwarder.source_digest,
        "runtime_source_digest",
        _pending_read(noted, tmp_path / "returned", None),
    )
    opened: list[tuple[int, float]] = []

    def pidfd_open(pid: int, *flags: int) -> int:
        if pidfds == "refused":  # a kernel without pidfds
            raise OSError(errno.ENOSYS, "Function not implemented")
        opened.append((pid, time.monotonic()))
        return os.pidfd_open(pid, *flags)

    watched = _Watched(pidfd_open=None if pidfds == "none" else pidfd_open)
    signals = _Signals(sends=True)
    monkeypatch.setattr(forwarder.children, "os", watched)
    monkeypatch.setattr(forwarder.children, "signal", signals)
    began = time.monotonic()
    try:
        took, said = _where_it_leads(monkeypatch, forwarder, tmp_path, "start")

        # The thread falls back at the deadline and not before either way, its read still pending,
        # and no signal goes by a bare id. The child between left on the byte that said whether
        # the pidfd was taken, long before.
        assert NOT_READ in said
        assert took >= SECONDS
        assert not (tmp_path / "returned").exists(), "the read returned before the outcome"
        _left_on_its_byte(watched, b"y" if pidfds == "taken" else b"n")
        reader = int(noted.read_text())
        if pidfds == "taken":
            # The pidfd was taken as the reader's id arrived, long before the deadline, and the
            # reader was ended through it.
            ((pid, at),) = opened
            assert (pid, at - began < SECONDS / 2) == (reader, True)
            assert signals.through_pidfd == [signal.SIGKILL]
            wait_until(lambda: not alive(reader), "the reader to be ended")
        else:
            # No pidfd, no signal: the reader ends when it finds its pipe closed.
            assert (opened, signals.through_pidfd) == ([], [])
            assert alive(reader), "the reader was signalled without a pidfd"
    finally:
        _end_stuck_reader(noted)


def _gone_read(noted: Path) -> Callable[..., str]:
    """A read whose process ends at once, while a process it started holds the pipe's end.

    That process notes its id and holds the pipe until the case's hang guard, as a reader would:
    the forwarder has no answer by its deadline.
    """

    def read(_root: str, _deadline: float) -> str:
        if not os.fork():
            noted.write_text(str(os.getpid()))
            time.sleep(HANG_GUARD_SECONDS)
        os._exit(0)

    return read


@pytest.mark.parametrize(
    "substitute",
    ["gone", "another"],
    ids=["the reader gone before its pidfd", "its id another process's"],
)
def test_a_pidfd_not_proven_to_name_the_reader_is_not_kept_and_nothing_is_signalled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, substitute: str
) -> None:
    forwarder = _forwarder_in(monkeypatch, tmp_path, SECONDS)
    noted = tmp_path / "reader"
    # Another process: a child of this test that sleeps, no child of the child between.
    other = 0 if substitute == "gone" else os.fork()
    if not other and substitute == "another":
        time.sleep(HANG_GUARD_SECONDS)
        os._exit(0)
    read = _gone_read(noted) if substitute == "gone" else _pending_read(noted, tmp_path / "r", None)
    monkeypatch.setattr(forwarder.source_digest, "runtime_source_digest", read)
    opened: list[tuple[int, tuple[str, int] | None]] = []

    def pidfd_open(pid: int, *flags: int) -> int:
        if substitute == "gone":
            wait_until(lambda: (state_of(pid) or ("X", 0))[0] in "ZX", "the reader to end")
        opened.append((pid, state_of(pid)))
        return os.pidfd_open(pid, *flags)

    def write(descriptor: int, data: bytes) -> int:
        if substitute == "another" and bytes(data).startswith(b"reader "):
            data = b"reader %d\n" % other  # the id answered is now another process's
        return os.write(descriptor, data)

    watched = _Watched(pidfd_open=pidfd_open, write=write)
    signals = _Signals(sends=False)  # no live signal to a process that may not be the reader
    monkeypatch.setattr(forwarder.children, "os", watched)
    monkeypatch.setattr(forwarder.children, "signal", signals)
    try:
        took, said = _where_it_leads(monkeypatch, forwarder, tmp_path, "start")

        # Nothing is signalled, the pidfd is declined, and the thread falls back at the deadline
        # and not before, while what holds the read's pipe is still there, pending.
        assert NOT_READ in said
        assert took >= SECONDS
        wait_until(
            lambda: noted.exists() and noted.read_text().isdigit(), "the read's process's id"
        )
        assert alive(int(noted.read_text())), "what held the read's pipe was ended"
        assert signals.through_pidfd == [], "a signal went through a pidfd not proven the reader's"
        ((pid, state),) = opened
        (middle,) = watched.forked
        if substitute == "gone":
            # The reader had ended, and its id was still its own: a zombie of the child between,
            # which no other process can take while the pidfd is opened.
            assert state == ("Z", middle)
        else:
            assert (pid, alive(other)) == (other, True)
        _left_on_its_byte(watched, b"n")
    finally:
        _end_stuck_reader(noted)
        if other:
            os.kill(other, signal.SIGKILL)  # this test's own child, not reaped yet
            os.waitpid(other, 0)


def test_the_child_between_leaves_at_once_when_the_forwarder_is_gone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    forwarder = _forwarder_in(monkeypatch, tmp_path, SECONDS)
    ids_from, ids_to = os.pipe()  # the forwarder's word: the ids of its child and grandchild
    go_from, go_to = os.pipe()  # this test's word to the forwarder: be gone

    def pidfd_open(pid: int, *_flags: int) -> int:
        # The forwarder has the reader's id; it tells it, and is gone before it sends its byte.
        os.write(ids_to, b"%d %d" % (watched.forked[0], pid))
        os.read(go_from, 1)
        os._exit(0)

    watched = _Watched(pidfd_open=pidfd_open)
    monkeypatch.setattr(forwarder.children, "os", watched)
    process = os.fork()  # the forwarder, in a process of its own that this test can lose
    if not process:
        try:
            os.close(ids_from)  # its ends of this test's pipes: the end of one is its word to go
            os.close(go_to)
            forwarder.children.read_identity(
                lambda: DIGEST, TimeoutError, time.monotonic() + SECONDS
            )
        finally:
            os._exit(0)
    os.close(ids_to)
    os.close(go_from)
    pidfds: list[int] = []
    try:
        # Both ids are still taken here: the forwarder waits and has not reaped its child, which
        # waits for its byte and has not reaped the reader.
        pidfds.extend(os.pidfd_open(int(pid)) for pid in os.read(ids_from, 64).split())
        os.write(go_to, b"g")
        os.waitpid(process, 0)
        gone_at = time.monotonic()

        # The end of its pipe: the child between leaves at once, and nothing of the start is left,
        # not even a zombie.
        assert select.select(pidfds[:1], [], [], SECONDS)[0], "the child between stayed"
        assert time.monotonic() - gone_at < SECONDS / 2
        wait_until(lambda: all(reaped(pidfd) for pidfd in pidfds), "the start's processes reaped")
    finally:
        for descriptor in (ids_from, go_to, *pidfds):
            os.close(descriptor)
        with contextlib.suppress(ChildProcessError):  # reaped above, unless the case failed first
            os.waitpid(process, 0)


def test_a_forwarder_started_with_the_end_of_its_children_ignored_reaps_each_child_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A socket path has 103 bytes: the seat's places in a short folder of their own.
    folder = Path(tempfile.mkdtemp(prefix="ars-", dir="/tmp"))
    try:
        took, said, after, watched, starters = _start_with_children_ignored(monkeypatch, folder)
    finally:
        shutil.rmtree(folder, ignore_errors=True)

    # Its main set the end of its children back to the default. It read the build's identity and
    # started the seat's server, whose end it saw before its deadline, the case's hang guard; each
    # child of its own, the intermediate and the server's starter, left by itself and was reaped by
    # it, and none is left to reap.
    assert after == signal.SIG_DFL
    assert "the seat's server ended before it listened" in said
    assert took < HANG_GUARD_SECONDS, "the start waited for its deadline"
    owned = [*watched.forked, *starters.forked]
    assert (len(owned), sorted(pid for pid, _ in watched.reaped)) == (2, sorted(owned))
    assert watched.by_id == [], "a child was ended by a signal"
    for child in owned:
        with pytest.raises(ChildProcessError):
            os.waitpid(child, os.WNOHANG)


def _start_with_children_ignored(
    monkeypatch: pytest.MonkeyPatch, folder: Path
) -> tuple[float, str, Any, _Watched, _Watched]:
    """A thread's start whose forwarder inherits the end of its children ignored.

    The build's read answers at once; the seat's server it starts ends at once, before it listens.
    Its time is the case's hang guard: a start that waited for its deadline would show it.
    What the start took and said, the end of children as the forwarder left it, and the forwarder's
    ``os`` of its reader and of its server's start, each noting the children forked and reaped.
    """

    forwarder = _forwarder_in(monkeypatch, folder, HANG_GUARD_SECONDS, servers=True)
    monkeypatch.setattr(forwarder.source_digest, "runtime_source_digest", lambda *_: DIGEST)
    server = folder / "server.py"
    server.write_text("")
    monkeypatch.setattr(forwarder, "SERVER_FILE", str(server))
    watched, starters = _Watched(), _Watched()
    monkeypatch.setattr(forwarder.children, "os", watched)
    monkeypatch.setattr(forwarder, "os", starters)
    before = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    try:
        took, said = _where_it_leads(monkeypatch, forwarder, folder, "start")
        return took, said, signal.getsignal(signal.SIGCHLD), watched, starters
    finally:
        signal.signal(signal.SIGCHLD, before)


def test_an_intermediate_that_inherits_the_end_of_its_children_ignored_keeps_the_readers_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    forwarder = _forwarder_in(monkeypatch, tmp_path, SECONDS)
    this = os.getpid()
    opened: list[tuple[str, int] | None] = []
    pidfds: list[int] = []

    def fork() -> int:
        forking = os.getpid()
        child = os.fork()
        if not child and forking == this:
            # The intermediate, the end of its children ignored as a forwarder may leave it.
            signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        return child

    def pidfd_open(pid: int, *flags: int) -> int:
        # The reader answers at once and ends; its id and the intermediate's are taken here, the
        # intermediate waiting for its byte: a pidfd of each, for what is left after the read.
        wait_until(lambda: (state_of(pid) or ("X", 0))[0] in "ZX", "the reader to end")
        opened.append(state_of(pid))
        pidfds.extend(os.pidfd_open(child) for child in (watched.forked[0], pid))
        return os.pidfd_open(pid, *flags)

    watched = _Watched(fork=fork, pidfd_open=pidfd_open)
    monkeypatch.setattr(forwarder.children, "os", watched)
    try:
        identity = forwarder.children.read_identity(
            lambda: DIGEST, TimeoutError, time.monotonic() + SECONDS
        )

        # The intermediate set the end of its child back to the default: the ended reader was
        # still its zombie, its id taken, when the pidfd was opened. The read's identity came back,
        # and the intermediate left on its byte and was reaped; nothing is left, not even a zombie.
        (middle,) = watched.forked
        assert opened == [("Z", middle)]
        assert identity == DIGEST
        _left_on_its_byte(watched, b"n")
        wait_until(lambda: all(reaped(pidfd) for pidfd in pidfds), "the read's processes reaped")
    finally:
        for pidfd in pidfds:
            os.close(pidfd)


@pytest.mark.parametrize("cause", ["fork", "listing"], ids=["no fork", "no descriptor listing"])
def test_a_reader_that_cannot_be_started_is_a_failure_known_at_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cause: str
) -> None:
    forwarder = _forwarder_in(monkeypatch, tmp_path, HANG_GUARD_SECONDS)

    class _CannotStart:
        """The forwarder's ``os`` on a machine with no room for another process, or on a system
        that lists no process's descriptors: the reader does not read, and says why."""

        def fork(self) -> int:
            if cause == "fork":
                raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
            return os.fork()

        def listdir(self, path: str) -> list[str]:
            if cause == "listing":
                raise FileNotFoundError(errno.ENOENT, "No such file or directory", path)
            return os.listdir(path)

        def __getattr__(self, name: str) -> Any:
            return getattr(os, name)

    monkeypatch.setattr(forwarder.children, "os", _CannotStart())
    why = {
        "fork": "Resource temporarily unavailable",
        "listing": "no listing of its open descriptors (/proc/self/fd or /dev/fd)",
    }[cause]

    for path in ("start", "call"):
        took, said = _where_it_leads(monkeypatch, forwarder, tmp_path, path)

        assert "the build's reader could not be started: " in said
        assert why in said
        assert took < HANG_GUARD_SECONDS, "a failure known at once waited for the time"
