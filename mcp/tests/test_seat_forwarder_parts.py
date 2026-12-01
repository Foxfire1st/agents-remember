"""The parts a forwarder and a seat's server share: the socket's place, the build's identity,
the opening lines, and what the forwarder may import."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.util
import io
import json
import math
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import agents_remember
import pytest
from agents_remember.kernel import source_digest
from agents_remember.mcp.seat import place, wire
from agents_remember.serving import build_info
from agents_remember.serving.server_bindings import ServerBindingRecord
from agents_remember_test_support.testing.waits import HANG_GUARD_SECONDS, wait_until

PACKAGE = Path(agents_remember.__file__).resolve().parent
SEAT_FOLDER = PACKAGE / "mcp" / "seat"
DIGEST = "sha256:" + "0123456789abcdef" * 4
LARGEST_UID = 2**32 - 1


def _by_path(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _folders(monkeypatch: pytest.MonkeyPatch, root: Path) -> tuple[Path, Path]:
    """Put the two places and the runtime parent under ``root``."""

    runtime, first, second = root / "run", root / "run" / "agents-remember", root / "second"
    monkeypatch.setattr(place, "runtime_parent", lambda uid: str(runtime))
    monkeypatch.setattr(place, "folder_candidates", lambda uid: (str(first), str(second)))
    return first, second


def test_the_two_places_come_from_the_uid_and_from_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("XDG_RUNTIME_DIR", "TMPDIR", "HOME", "AR_SOCKET_DIR"):
        monkeypatch.setenv(name, "/somewhere/long/" + "x" * 200)

    assert place.runtime_parent(1000) == "/run/user/1000"
    assert place.folder_candidates(1000) == (
        "/run/user/1000/agents-remember",
        "/tmp/agents-remember-1000",
    )


def test_the_folder_is_the_first_place_where_the_runtime_folder_is_the_users(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first, second = _folders(monkeypatch, tmp_path)

    # No runtime folder of the user: the second place, made for the user alone.
    assert place.socket_folder() == str(second)
    assert stat.S_IMODE(second.stat().st_mode) == 0o700
    assert not first.exists()

    (tmp_path / "run").mkdir()
    assert place.socket_folder() == str(first)
    assert stat.S_IMODE(first.stat().st_mode) == 0o700

    # A runtime folder that is a link is not the user's real folder: the second place again.
    (tmp_path / "run").rename(tmp_path / "elsewhere")
    (tmp_path / "run").symlink_to(tmp_path / "elsewhere")
    assert place.socket_folder() == str(second)


def test_a_folder_that_is_not_the_users_alone_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, second = _folders(monkeypatch, tmp_path)

    # The mode is set after the folder exists, so that no umask takes the group's bits away.
    second.mkdir()
    second.chmod(0o750)
    assert stat.S_IMODE(second.stat().st_mode) == 0o750
    with pytest.raises(place.NoSocketFolder, match="open to other users"):
        place.socket_folder()

    second.chmod(0o700)
    with pytest.raises(place.NoSocketFolder, match="belongs to another user"):
        place.socket_folder(uid=os.getuid() + 1)

    second.rmdir()
    second.symlink_to(tmp_path)
    with pytest.raises(place.NoSocketFolder, match="is not a folder"):
        place.socket_folder()

    second.unlink()
    second.write_text("a file", encoding="utf-8")
    with pytest.raises(place.NoSocketFolder, match="is not a folder"):
        place.socket_folder()


def test_the_path_is_short_whatever_the_seat_the_settings_file_and_the_uid_are() -> None:
    deep_settings = "/home/" + "deep/" * 800 + "agents-remember-settings.json"
    for folder in place.folder_candidates(LARGEST_UID):
        path = place.socket_path(folder, "seat-" + "x" * 500, deep_settings, DIGEST)
        assert len(os.fsencode(path)) <= 75 < place.SOCKET_PATH_LIMIT
        assert os.path.dirname(path) == folder
    assert place.log_path("/f/a.b.sock") == "/f/a.b.log"
    assert place.temporary_path("/f/a.b.sock", 41) == "/f/a.b.41.tmp"
    # An ended server's log has no socket of its name, so the next start's sweep reclaims it.
    assert place.ended_log_path("/f/a.b.sock", 41) == "/f/a.b.41.log"


def test_two_seats_two_settings_files_and_two_builds_never_share_a_socket() -> None:
    def name(seat: str = "seat-a", settings: str = "/install/s.json", build: str = DIGEST) -> str:
        return place.socket_path("/f", seat, settings, build)

    same = name()
    assert name() == same
    assert name(seat="seat-b") != same
    # A sandbox's seat is served with the sandbox's settings file, an installation's with its own.
    assert name(settings="/sandbox/s.json") != same
    assert name(build="sha256:" + "f" * 64) != same
    # The seat's part and the build's part are separate: another build keeps the seat's part.
    assert name(build="sha256:" + "f" * 64).split(".")[0] == same.split(".")[0]


def _expected_digest(files: dict[str, bytes]) -> str:
    digest = hashlib.sha256(b"agents-remember-python-source-v1\0")
    # Ordered folder by folder: "pkg/b.py" stands before "pkg-x.py", which plain text order
    # would put first.
    for relative in sorted(files, key=lambda name: name.split("/")):
        body = files[relative]
        digest.update(relative.encode() + b"\0" + str(len(body)).encode() + b"\0" + body)
    return f"sha256:{digest.hexdigest()}"


def test_the_build_identity_is_one_rule_with_or_without_the_built_in_hash_module(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    files = {
        "a.py": b"A = 1\n",
        "pkg/b.py": b"",
        "pkg-x.py": b"X = 1\n",
        "pkg/deep/c.py": b"C = 3\n" * 1000,
    }
    for relative, body in files.items():
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_bytes(body)
    (tmp_path / "pkg" / "__pycache__").mkdir()
    (tmp_path / "pkg" / "__pycache__" / "b.py").write_bytes(b"not source")
    (tmp_path / "notes.txt").write_bytes(b"not source either")
    expected = _expected_digest(files)
    rule_file = PACKAGE / "kernel" / "source_digest.py"

    # The serving identity and the forwarder use the one function of the one file.
    assert build_info.runtime_source_digest is source_digest.runtime_source_digest
    assert source_digest.runtime_source_digest(tmp_path) == expected
    assert source_digest.runtime_source_digest(str(tmp_path)) == expected
    assert _by_path(rule_file, "_digest_built_in").runtime_source_digest(tmp_path) == expected
    # An interpreter without the built-in module takes the same value from ``hashlib``.
    monkeypatch.setitem(sys.modules, "_sha2", None)
    without = _by_path(rule_file, "_digest_hashlib")
    assert without.sha256 is hashlib.sha256
    assert without.runtime_source_digest(tmp_path) == expected

    assert source_digest.runtime_source_digest(tmp_path / "nothing-here") is None
    (tmp_path / "a.py").write_bytes(b"A = 2\n")
    assert source_digest.runtime_source_digest(tmp_path) != expected


def test_the_opening_lines_are_read_back_and_anything_else_is_not_an_opening() -> None:
    greeting = wire.greeting(DIGEST, 4321)
    assert greeting.endswith(b"\n")
    assert wire.read_opening(greeting.rstrip(b"\n"), wire.GREETING_WORD) == {
        "protocol": wire.PROTOCOL_VERSION,
        "digest": DIGEST,
        "pid": 4321,
    }
    assert wire.read_opening(wire.hello(wire.OPENED_AT_START), wire.HELLO_WORD) == {
        "protocol": wire.PROTOCOL_VERSION,
        "opened": "start",
    }
    after_loss = wire.read_opening(wire.hello(wire.OPENED_AFTER_LOSS, DIGEST), wire.HELLO_WORD)
    assert after_loss == {
        "protocol": wire.PROTOCOL_VERSION,
        "opened": "after-loss",
        "lostDigest": DIGEST,
    }
    for line in (greeting, b'{"jsonrpc":"2.0"}', wire.HELLO_WORD + b"not json", b""):
        assert wire.read_opening(line, wire.HELLO_WORD) is None
    assert wire.read_opening(wire.HELLO_WORD + b"[1]", wire.HELLO_WORD) is None
    answer = json.loads(wire.error_answer(7, wire.ERROR_SERVER_RESTARTED, "text"))
    assert answer == {"jsonrpc": "2.0", "id": 7, "error": {"code": -32001, "message": "text"}}


def _top_level_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.add((node.module or "").split(".")[0] if node.level == 0 else ".")
        elif isinstance(node, ast.Try):
            for inner in ast.walk(node):
                if isinstance(inner, ast.ImportFrom):
                    found.add((inner.module or "").split(".")[0])
    return found


def test_the_forwarder_loads_the_standard_library_and_five_files_by_path_and_no_thread() -> None:
    probe = (
        "import importlib.util, json, sys\n"
        "spec = importlib.util.spec_from_file_location('_ar_seat_forwarder', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "print(json.dumps(sorted(sys.modules)))\n"
        "shared = (module.place, module.wire, module.children, module.binding, module.source_digest)\n"
        "print(json.dumps([part.__file__ for part in shared]))\n"
    )
    ran = subprocess.run(
        [sys.executable, "-I", "-S", "-c", probe, str(SEAT_FOLDER / "forwarder.py")],
        capture_output=True,
        text=True,
        check=True,
        cwd="/",
    )
    names, shared = (json.loads(line) for line in ran.stdout.splitlines())

    foreign = {
        name
        for name in names
        if name.split(".")[0] not in sys.stdlib_module_names and name != "__main__"
    }
    assert foreign == set(), "the forwarder imports only the standard library"
    # It forks its build's reader: with no module that starts a thread, no other thread can hold
    # a lock the fork copies. A thread's real process counts one thread while its reader reads.
    assert "threading" not in names
    # What it shares with the product it loads by file path, so no package of the product runs.
    assert shared == [
        str(SEAT_FOLDER / "place.py"),
        str(SEAT_FOLDER / "wire.py"),
        str(SEAT_FOLDER / "children.py"),
        str(SEAT_FOLDER / "binding.py"),
        str(PACKAGE / "kernel" / "source_digest.py"),
    ]
    # Neither the files it loads nor the server's entry name a module of the product where they
    # are loaded; the entry imports the product only inside its function, after the socket.
    for path in (*sorted(SEAT_FOLDER.glob("*.py")), PACKAGE / "kernel" / "source_digest.py"):
        named = _top_level_imports(path)
        assert named <= set(sys.stdlib_module_names), f"{path.name} imports {sorted(named)}"


def test_a_seat_server_loads_for_its_start_what_a_plain_server_loads() -> None:
    probe = (
        "import json, sys\n"
        "import agents_remember.mcp.server\n"
        "plain = set(sys.modules)\n"
        "import agents_remember.mcp.seat_server\n"
        "print(json.dumps(sorted(set(sys.modules) - plain)))\n"
    )
    ran = subprocess.run(
        [sys.executable, "-P", "-c", probe], capture_output=True, text=True, check=True, cwd="/"
    )
    more = {name for name in json.loads(ran.stdout) if name.startswith("agents_remember.")}

    # Its own files and no other of the product: what a tool needs, that tool's first call loads.
    # A module loaded for the start stands before the first answer of every seat.
    assert more == {
        "agents_remember.mcp.seat",
        "agents_remember.mcp.seat.place",
        "agents_remember.mcp.seat.wire",
        "agents_remember.mcp.seat_server",
        "agents_remember.mcp.seat_serving_record",
    }


@pytest.fixture
def short_folder() -> Iterator[Path]:
    """A folder whose socket paths fit, whatever the test's own folder is."""

    folder = Path(tempfile.mkdtemp(prefix="ars-", dir="/tmp"))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_an_ending_server_gives_up_its_names_once_and_never_touches_the_next_servers(
    short_folder: Path,
) -> None:
    serve = _by_path(SEAT_FOLDER / "serve.py", "_ar_seat_serve_under_test")
    path = str(short_folder / "seat.build.sock")
    log, ended = Path(place.log_path(path)), Path(place.ended_log_path(path, os.getpid()))
    first = serve.publish(path)
    log.write_bytes(b"what the first server wrote\n")
    ending = serve.Published(path)

    ending.leave()

    assert not os.path.lexists(path)
    assert not log.exists(), "the shared name is free for the next server's log"
    assert ended.read_bytes() == b"what the first server wrote\n"
    first.close()

    # The next server of the seat has the freed path and a log under the shared name, while the
    # first one is still on its way out.
    second = serve.publish(path)
    try:
        log.write_bytes(b"what the second server wrote\n")
        ending.leave()
        ending.fail()
        ending.remove_log()

        assert not ended.exists(), "a server that ended as it should leaves no log"
        assert stat.S_ISSOCK(os.lstat(path).st_mode), "the second server's socket is still there"
        assert log.read_bytes() == b"what the second server wrote\n"

        # A server that fails gives up its path too, and leaves its log where the forwarder
        # that started it reads the cause.
        failing = serve.Published(path)
        failing.fail()
        failing.remove_log()

        assert not os.path.lexists(path)
        assert log.read_bytes() == b"what the second server wrote\n"
    finally:
        second.close()


def _left_session(forwarder: ModuleType, link: socket.socket | None, rest: bytes = b"") -> Any:
    """A forwarder's session whose harness has closed its side, on pipes of the test's own."""

    source, closed = os.pipe()
    os.close(closed)
    harness_reads, sink = os.pipe()
    session = forwarder.Session(SimpleNamespace(digest=DIGEST), link, rest)
    session.source, session.sink, session.harness_reads = source, sink, harness_reads
    return session


def _answers_after_the_forwarder_closed_its_side(server: socket.socket, answers: bytes) -> None:
    def answer() -> None:
        while server.recv(65536):
            pass
        server.sendall(answers)
        server.close()

    threading.Thread(target=answer, daemon=True).start()


def _fill(descriptor: int) -> int:
    """Fill a pipe until it takes no more; returns how many bytes that were."""

    os.set_blocking(descriptor, False)
    written = 0
    with contextlib.suppress(BlockingIOError):
        while True:
            written += os.write(descriptor, b" " * 4096)
    return written


def _read_all(descriptor: int) -> bytes:
    with os.fdopen(descriptor, "rb") as stream:
        return stream.read()


def test_what_waits_for_the_harness_when_it_closes_its_side_reaches_it_in_whole_frames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forwarder = _by_path(SEAT_FOLDER / "forwarder.py", "_ar_seat_forwarder_under_test")
    one, two = b'{"jsonrpc":"2.0","id":1,"result":{}}\n', b'{"jsonrpc":"2.0","id":2,"result":{}}\n'

    # The server's last answers come after the harness has left: the head of the first was
    # read before, and the last one is cut by the server's end.
    link, server = socket.socketpair()
    session = _left_session(forwarder, link, one[:20])
    _answers_after_the_forwarder_closed_its_side(server, one[20:] + two + two[:20])
    assert session.run() == 0
    os.close(session.sink)
    assert _read_all(session.harness_reads) == one + two

    # An answer this process wrote itself, with no server, waits behind a harness that is slow
    # to read: it is still written.
    monkeypatch.setattr(forwarder, "DRAIN_SECONDS", HANG_GUARD_SECONDS)
    refusal = forwarder.wire.error_answer(7, forwarder.wire.ERROR_SERVER_UNREACHABLE, "no server")
    session = _left_session(forwarder, None)
    filled = _fill(session.sink)
    session.to_harness += refusal
    leaving, finish = threading.Event(), session._finish
    session._finish = lambda: (leaving.set(), finish())
    left = threading.Thread(target=session.run, daemon=True)
    left.start()
    # The harness reads on only when the forwarder has seen its side closed.
    assert leaving.wait(HANG_GUARD_SECONDS)
    received = os.read(session.harness_reads, filled)
    left.join(HANG_GUARD_SECONDS)
    assert not left.is_alive()
    os.close(session.sink)
    received += _read_all(session.harness_reads)
    assert received.strip(b" ") == refusal

    # A harness that takes nothing does not hold the forwarder longer than its stated time.
    monkeypatch.setattr(forwarder, "DRAIN_SECONDS", 0.2)
    link, server = socket.socketpair()
    session = _left_session(forwarder, link)
    _fill(session.sink)
    _answers_after_the_forwarder_closed_its_side(server, one)
    left = threading.Thread(target=session.run, daemon=True)
    left.start()
    left.join(HANG_GUARD_SECONDS)
    assert not left.is_alive(), "the forwarder waits for a harness that does not read"
    os.close(session.sink)
    os.close(session.harness_reads)

    # An answer that came with the harness's leaving is written also when the server then says
    # nothing more and keeps the connection: another call of the session still runs in it.
    link, server = socket.socketpair()
    server.sendall(one)
    session = _left_session(forwarder, link)
    assert session.run() == 0
    os.close(session.sink)
    assert _read_all(session.harness_reads) == one
    server.close()


def test_an_opening_that_was_answered_with_an_error_is_not_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forwarder = _by_path(SEAT_FOLDER / "forwarder.py", "_ar_seat_forwarder_under_test")
    first = b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}'
    again = b'{"jsonrpc":"2.0","id":2,"method":"initialize","params":{}}'
    link, lost_server = socket.socketpair()
    seat = SimpleNamespace(digest=DIGEST, locate=lambda _deadline: None)
    session = forwarder.Session(seat, link, b"")
    session.harness_frame(first)

    def no_server(*_arguments: object) -> None:
        raise forwarder.NoServer("nothing can be started")

    # The server is lost before it answered the opening, and no other can be reached.
    monkeypatch.setattr(forwarder, "open_link", no_server)
    lost_server.close()
    session.lost()
    (refused,) = [json.loads(line) for line in bytes(session.to_harness).splitlines()]
    assert (refused["id"], refused["error"]["code"]) == (1, forwarder.wire.ERROR_SERVER_RESTARTED)

    # The harness opens the session again. The new server gets that opening and not the one
    # the harness already has an answer to: no request is answered twice.
    new_link, new_server = socket.socketpair()
    new_server.setblocking(False)
    monkeypatch.setattr(forwarder, "open_link", lambda *_arguments: (new_link, b""))
    session.harness_frame(again)
    with pytest.raises(BlockingIOError):
        new_server.recv(65536)
    assert bytes(session.to_server) == again + b"\n"
    new_link.close()
    new_server.close()


class _SteppedClock:
    """A forwarder's clock in a test: it moves only when one of the forwarder's steps waits."""

    def __init__(self, per_look: float = 0.0) -> None:
        self.now = 0.0
        self.per_look = per_look

    def monotonic(self) -> float:
        self.now += self.per_look
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


def _forwarder_in(
    monkeypatch: pytest.MonkeyPatch, folder: Path, clock: _SteppedClock
) -> ModuleType:
    """The forwarder on ``clock``, with no runtime folder and its second place in ``folder``."""

    forwarder = _by_path(SEAT_FOLDER / "forwarder.py", "_ar_seat_forwarder_under_test")
    monkeypatch.setattr(forwarder, "time", clock)
    monkeypatch.setattr(forwarder.source_digest, "time", clock, raising=False)
    monkeypatch.setattr(forwarder.place, "time", clock, raising=False)
    # The build's reader is a real process: the wait for it takes real time and no step's. The
    # reader reads on its own copy of the clock, so the time its read takes is not the forwarder's.
    monkeypatch.setattr(
        forwarder.children, "time", SimpleNamespace(monotonic=clock.monotonic, sleep=time.sleep)
    )
    monkeypatch.setattr(forwarder.place, "runtime_parent", lambda uid: str(folder / "none"))
    monkeypatch.setattr(
        forwarder.place, "folder_candidates", lambda uid: (str(folder / "none" / "ar"), str(folder))
    )
    return forwarder


def test_every_step_of_a_threads_start_ends_at_its_one_deadline(
    monkeypatch: pytest.MonkeyPatch, short_folder: Path
) -> None:
    clock = _SteppedClock()
    forwarder = _forwarder_in(monkeypatch, short_folder, clock)
    monkeypatch.setattr(forwarder, "STARTED", clock.now)
    # Thirty sockets of dead servers, each of which a probe waits for as long as it may: a sweep
    # without the deadline takes thirty seconds and then starts a server.
    for number in range(30):
        (short_folder / f"dead{number:02}.build.sock").touch()

    def probe_that_waits(path: str, timeout: float = forwarder.CONNECT_SECONDS) -> bool:
        clock.now += timeout
        return True

    started: list[float] = []
    fell_back: list[tuple[float, str]] = []

    def spawn(*_arguments: object) -> int:
        started.append(clock.now)
        raise OSError("not started by this test")

    monkeypatch.setattr(forwarder, "refuses", probe_that_waits)
    monkeypatch.setattr(forwarder, "spawn", spawn)
    monkeypatch.setattr(
        forwarder, "fall_back", lambda _seat, reason: fell_back.append((clock.now, reason)) or 1
    )

    assert forwarder.main(["--seat", "seat-a", "--config", str(short_folder / "s.json")]) == 1

    assert started == [], "a server was started after the thread's deadline"
    assert fell_back == [(forwarder.DEADLINE_SECONDS, forwarder.TIME_OVER)]
    # The sweep stopped at the deadline, the last probe cut to the half second left; the next
    # start in the folder clears the rest.
    assert len(list(short_folder.glob("dead*.sock"))) == 30 - math.ceil(forwarder.DEADLINE_SECONDS)


def test_a_calls_attempt_ends_at_its_deadline_counted_from_before_the_build_is_read(
    monkeypatch: pytest.MonkeyPatch, short_folder: Path
) -> None:
    clock = _SteppedClock()
    forwarder = _forwarder_in(monkeypatch, short_folder, clock)
    seat = forwarder.Seat({"--seat": "seat-a", "--config": str(short_folder / "s.json")})
    read_the_build = seat.locate

    def slow_read(*arguments: object) -> None:
        clock.now += 10.0
        read_the_build(*arguments)

    seat.locate = slow_read
    call = b'{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{}}'
    # Another starter holds the folder's lock for longer than any attempt.
    lock = place.open_lock(str(short_folder))
    try:
        assert place.try_lock(lock)
        session = forwarder.Session(seat, None, b"")
        session.harness_frame(call)
    finally:
        os.close(lock)

    (answer,) = [json.loads(line) for line in bytes(session.to_harness).splitlines()]
    assert (answer["id"], answer["error"]["code"]) == (7, forwarder.wire.ERROR_SERVER_UNREACHABLE)
    assert "lock was not free within the time" in answer["error"]["message"]
    # Ten seconds of reading the build and the wait for the lock share the call's one attempt.
    assert clock.now == pytest.approx(forwarder.DEADLINE_SECONDS, abs=0.05)


def test_a_starter_that_does_not_leave_is_ended_at_the_deadline() -> None:
    forwarder = _by_path(SEAT_FOLDER / "forwarder.py", "_ar_seat_forwarder_under_test")
    sleeper = shutil.which("sleep")
    assert sleeper is not None
    # A child of this process that stays, where the forwarder's starter leaves at once.
    starter = os.posix_spawn(sleeper, ["sleep", "60"], dict(os.environ))
    began = time.monotonic()

    try:
        with pytest.raises(forwarder.NoServer, match="could not be started within the time"):
            forwarder.reap_starter(starter, began + 0.2)

        assert time.monotonic() - began < HANG_GUARD_SECONDS

        def reaped() -> bool:
            # Looked at, not waited for: the reap must be the forwarder's.
            try:
                os.waitid(os.P_PID, starter, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                return True
            return False

        # Ended once at the deadline and reaped as its end came, off the start's path: no process
        # of this id is left.
        wait_until(reaped, "the starter ended at the deadline to be reaped")
    finally:
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)


class _LinkThatStalls:
    """A connection whose peer greets, then stops reading: a send waits its whole timeout."""

    def __init__(self, clock: _SteppedClock, *, answer_after: float = 0.0, stalls: int = 1) -> None:
        self.clock, self.answer_after, self.stalls = clock, answer_after, stalls
        self.timeout: float | None = None
        self.sent: list[tuple[float, float | None]] = []
        self.closed = False

    def settimeout(self, seconds: float | None) -> None:
        self.timeout = seconds

    def setblocking(self, _blocking: bool) -> None:
        self.timeout = None

    def sendall(self, _data: bytes) -> None:
        self.sent.append((self.clock.now, self.timeout))
        if len(self.sent) >= self.stalls:
            assert self.timeout is not None, "a send without a timeout waits forever"
            self.clock.now += self.timeout
            raise TimeoutError("the peer read nothing")

    def recv(self, _size: int) -> bytes:
        self.clock.now += self.answer_after
        return b'{"jsonrpc":"2.0","id":1,"result":{}}\n'

    def close(self) -> None:
        self.closed = True


def test_a_hello_that_is_not_read_ends_the_start_at_its_deadline(
    monkeypatch: pytest.MonkeyPatch, short_folder: Path
) -> None:
    clock = _SteppedClock()
    forwarder = _forwarder_in(monkeypatch, short_folder, clock)
    monkeypatch.setattr(forwarder, "STARTED", clock.now)
    link = _LinkThatStalls(clock)
    joined: list[float] = []

    def join(_seat: object, deadline: float) -> _LinkThatStalls:
        # The server answers late in the thread's time and greets; then it reads nothing.
        if not joined:
            clock.now = deadline - 0.25
        forwarder.time_left(deadline)
        joined.append(clock.now)
        return link

    fell_back: list[tuple[float, str]] = []
    monkeypatch.setattr(forwarder, "join", join)
    monkeypatch.setattr(forwarder, "_greeted", lambda *_arguments: b"")
    monkeypatch.setattr(
        forwarder, "fall_back", lambda _seat, reason: fell_back.append((clock.now, reason)) or 1
    )

    assert forwarder.main(["--seat", "seat-a", "--config", str(short_folder / "s.json")]) == 1

    # The hello had the quarter second that was left; no retry began after the deadline.
    assert link.sent == [(forwarder.DEADLINE_SECONDS - 0.25, 0.25)]
    assert link.closed
    assert fell_back == [(forwarder.DEADLINE_SECONDS, forwarder.TIME_OVER)]


def test_a_calls_attempt_ends_at_its_deadline_when_the_new_server_takes_its_opening_late(
    monkeypatch: pytest.MonkeyPatch, short_folder: Path
) -> None:
    clock = _SteppedClock()
    forwarder = _forwarder_in(monkeypatch, short_folder, clock)
    seat = forwarder.Seat({"--seat": "seat-a", "--config": str(short_folder / "s.json")})
    # The new server answers the session's opening when a quarter second of the attempt is left,
    # then reads nothing: the initialized notice gets that quarter second, not a fresh wait.
    link = _LinkThatStalls(clock, answer_after=forwarder.DEADLINE_SECONDS - 0.25, stalls=2)
    monkeypatch.setattr(forwarder, "open_link", lambda *_arguments: (link, b""))
    session = forwarder.Session(seat, None, b"")
    session.opening = b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}'
    session.opening_key = forwarder._key(1)
    session.opened = b'{"jsonrpc":"2.0","method":"notifications/initialized"}'
    session.greeted = True

    session.harness_frame(b'{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{}}')

    (answer,) = [json.loads(line) for line in bytes(session.to_harness).splitlines()]
    assert (answer["id"], answer["error"]["code"]) == (7, forwarder.wire.ERROR_SERVER_UNREACHABLE)
    assert "did not answer the session's opening" in answer["error"]["message"]
    assert link.sent[1] == (forwarder.DEADLINE_SECONDS - 0.25, 0.25)
    assert clock.now == pytest.approx(forwarder.DEADLINE_SECONDS)
    assert link.closed


def test_a_build_read_that_ends_after_the_deadline_is_not_waited_for_at_start_or_in_a_call(
    monkeypatch: pytest.MonkeyPatch, short_folder: Path
) -> None:
    clock = _SteppedClock()
    forwarder = _forwarder_in(monkeypatch, short_folder, clock)
    monkeypatch.setattr(forwarder, "STARTED", clock.now)

    class _LastRead(io.BytesIO):
        def read(self, *arguments: Any) -> bytes:
            clock.now += 15.25  # a controlled read: it ends 0.25 s past the bound
            return super().read(*arguments)

    # One file, read last: it starts in time and ends 15.25 s after it, on the reader's clock.
    monkeypatch.setattr(
        forwarder.source_digest,
        "_python_files",
        lambda _root, _folder, found: found.append(("final.py",)),
    )
    monkeypatch.setattr(
        forwarder.source_digest,
        "open",
        lambda *_arguments, **_options: _LastRead(b"x = 1\n"),
        raising=False,
    )
    joined: list[object] = []
    fell_back: list[tuple[float, str]] = []
    monkeypatch.setattr(forwarder, "open_link", lambda *arguments: joined.append(arguments))
    monkeypatch.setattr(
        forwarder, "fall_back", lambda _seat, reason: fell_back.append((clock.now, reason)) or 1
    )
    settings = str(short_folder / "s.json")

    assert forwarder.main(["--seat", "seat-a", "--config", settings]) == 1
    seat = forwarder.Seat({"--seat": "seat-a", "--config": settings})
    session = forwarder.Session(seat, None, b"")
    session.harness_frame(b'{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{}}')

    # The forwarder's clock did not move: the read's time was its reader's. The thread falls back
    # and the call fails with the same cause, and the late read joins no server.
    assert fell_back == [(0.0, "the build's source was not read within the time")]
    (answer,) = [json.loads(line) for line in bytes(session.to_harness).splitlines()]
    assert (answer["id"], answer["error"]["code"]) == (7, forwarder.wire.ERROR_SERVER_UNREACHABLE)
    assert "the build's source was not read within the time" in answer["error"]["message"]
    assert (clock.now, joined, seat.digest) == (0.0, [], None)
    # The same read on its own: it began in time, so only the look after it can refuse it.
    clock.now = 0.0
    with pytest.raises(forwarder.source_digest.TimeOver):
        forwarder.source_digest.runtime_source_digest(str(short_folder), forwarder.DEADLINE_SECONDS)
    assert clock.now == 15.25


def _greets_once(listener: socket.socket, greeting: bytes, heard: list[bytes]) -> threading.Thread:
    """A stand-in server's next connection: it greets, then keeps all the forwarder says."""

    def serve() -> None:
        connection, _ = listener.accept()
        with connection:
            connection.sendall(greeting)
            said = b""
            while chunk := connection.recv(65536):
                said += chunk
            heard.append(said)

    serving = threading.Thread(target=serve, daemon=True)
    serving.start()
    return serving


def test_a_server_is_joined_only_when_its_greeting_names_this_threads_protocol_and_build(
    monkeypatch: pytest.MonkeyPatch, short_folder: Path
) -> None:
    forwarder = _by_path(SEAT_FOLDER / "forwarder.py", "_ar_seat_forwarder_under_test")
    other_build, other_protocol = "sha256:" + "f" * 64, wire.PROTOCOL_VERSION + 1
    later = {"protocol": other_protocol, "digest": DIGEST, "pid": 1}
    seat = SimpleNamespace(
        digest=DIGEST, folder=str(short_folder), path=str(short_folder / "seat.build.sock")
    )
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(seat.path)
    listener.listen()
    # A refusal is not met by a start: the path stays the refused server's.
    monkeypatch.setattr(forwarder, "start_server", lambda *_arguments: pytest.fail("started"))
    deadline = time.monotonic() + HANG_GUARD_SECONDS
    try:
        # Each field on its own: the same protocol with another build, and the same build with
        # another protocol, which alone tells the thread to reload its seat.
        for greeting, refused, said in (
            (wire.greeting(other_build, 1), forwarder.NoServer, f"runs build {other_build}"),
            (
                wire.GREETING_WORD + json.dumps(later).encode() + b"\n",
                forwarder.OtherProtocol,
                f"speaks forwarder protocol {other_protocol}",
            ),
        ):
            heard: list[bytes] = []
            serving = _greets_once(listener, greeting, heard)
            with pytest.raises(forwarder.NoServer, match=said) as raised:
                forwarder.open_link(seat, deadline, wire.OPENED_AT_START)
            serving.join(HANG_GUARD_SECONDS)
            assert type(raised.value) is refused
            assert heard == [b""], "the thread left without naming itself: it did not join"

        heard = []
        serving = _greets_once(listener, wire.greeting(DIGEST, 1), heard)
        link, rest = forwarder.open_link(seat, deadline, wire.OPENED_AT_START)
        link.close()
        serving.join(HANG_GUARD_SECONDS)
        assert (rest, heard) == (b"", [wire.hello(wire.OPENED_AT_START)])
    finally:
        listener.close()


def test_forwarder_binding_registration_writes_refreshes_and_cleans(tmp_path: Path) -> None:
    forwarder = _by_path(SEAT_FOLDER / "forwarder.py", "_ar_seat_forwarder_binding_test")
    first_dir = tmp_path / "bindings-a"
    second_dir = tmp_path / "bindings-b"
    info_a: dict[str, object] = {
        "bindingsDir": str(first_dir),
        "configPath": str(tmp_path / "settings.json"),
        "bindingState": "bound",
        "binding": {
            "agentId": "3b7c1d2e-5f4a-4c6b-9d8e-0a1b2c3d4e5f",
            "requestId": "9f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a",
            "role": "worker",
            "sprintDocumentRef": None,
            "masterDocumentRef": {"repository": "agents-remember", "path": "m/task.json"},
            "taskDocumentRef": {"repository": "agents-remember", "path": "m/leaf.json"},
        },
        "unreadableReason": None,
    }
    encoded = wire.greeting(DIGEST, 4321, info_a)
    assert len(encoded) < wire.OPENING_LINE_LIMIT
    decoded = wire.read_opening(encoded.rstrip(b"\n"), wire.GREETING_WORD)
    assert decoded is not None and decoded["bindingInfo"] == info_a

    reg = forwarder.binding.BindingRegistration()
    first_path = Path(reg.refresh(info_a))
    assert first_path == first_dir / f"{os.getpid()}.json"
    record = ServerBindingRecord.model_validate_json(first_path.read_text(encoding="utf-8"))
    assert record.pid == os.getpid()
    assert record.parentPid == os.getppid()
    assert record.detached is False
    assert record.bindingState == "bound"
    assert record.binding is not None and record.binding.role == "worker"

    # Refreshing into a new bindingsDir removes the previous file and writes the updated payload.
    info_b = {
        **info_a,
        "bindingsDir": str(second_dir),
        "bindingState": "unreadable",
        "binding": None,
        "unreadableReason": "bad AR_ROLE",
    }
    second_path = Path(reg.refresh(info_b))
    assert not first_path.exists()
    assert second_path == second_dir / f"{os.getpid()}.json"
    refreshed = ServerBindingRecord.model_validate_json(second_path.read_text(encoding="utf-8"))
    assert refreshed.bindingState == "unreadable"
    assert refreshed.unreadableReason == "bad AR_ROLE"

    reg.cleanup()
    assert not second_path.exists()


def test_a_forwarder_that_falls_back_has_written_no_binding_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The forwarder's record is written only after a server greeted, so the fallback has none."""

    forwarder = _by_path(SEAT_FOLDER / "forwarder.py", "_ar_seat_forwarder_fallback_order")
    events: list[object] = []

    class Watched(forwarder.binding.BindingRegistration):
        def refresh(self, info: dict[str, object]) -> str | None:
            events.append("record written")
            return super().refresh(info)

    def no_server(_seat: object, _deadline: float, _word: bytes) -> None:
        raise forwarder.NoServer("no server answered")

    # What main does to the process itself is left out, so the test's own process stays as it is.
    monkeypatch.setattr(forwarder.signal, "signal", lambda *_: None)
    monkeypatch.setattr(forwarder.children, "own_children", lambda: None)
    monkeypatch.setattr(forwarder.binding, "BindingRegistration", Watched)
    monkeypatch.setattr(forwarder.Seat, "locate", lambda _self, _deadline: None)
    monkeypatch.setattr(forwarder, "open_link", no_server)
    monkeypatch.setattr(forwarder, "fall_back", lambda _seat, reason: events.append(reason) or 1)

    assert forwarder.main(["--seat", "seat-a", "--config", str(tmp_path / "settings.json")]) == 1
    assert events == ["no server answered"]
