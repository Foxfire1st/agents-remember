"""Real forwarders and seat servers for tests, in a socket folder of the test's own.

The forwarder's and the server's code run unchanged, as the processes a harness would start. A
small launcher stands before the forwarder and replaces the folder the forwarder finds for the
user, so a test leaves nothing in the user's real socket folder and never meets a server of a
real seat. The launcher also sets what a test changes: the forwarder's total time, the file it
starts as the seat's server, the interpreter it starts it with and what the child between it and
its build's reader does. The product has no option for any of them.

A thread's total time is long unless a case is about it: a server that starts slowly on a busy
machine then still serves the thread, and no case meets the fallback by the machine's speed.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import queue
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import agents_remember
from agents_remember.kernel import source_digest
from agents_remember.mcp.seat import place
from agents_remember_test_support.testing.waits import HANG_GUARD_SECONDS, wait_until

PACKAGE = Path(agents_remember.__file__).resolve().parent
FORWARDER = PACKAGE / "mcp" / "seat" / "forwarder.py"
ANSWER_SECONDS = 120.0
# Far beyond any server start, also on a busy machine, and below no wait of a case.
LONG_TOTAL = 600.0
# The bound the forwarder keeps (Addendum 1): its fallback, and a call's failed attempt, at most this
# long after their start. The forwarder's own deadline is half a second inside it.
BOUND_SECONDS = 15.0
OPENING = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "seat-test", "version": "0"},
}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}

LAUNCHER = '''\
"""Run the product's forwarder with the user's socket folder at the place of argument one.

Argument pairs that follow the forwarder's file and begin with --test- are the test's own:
--test-server-entry <file> replaces the file the forwarder starts as the seat's server,
--test-total-seconds <seconds> the forwarder's deadline, at its start and for a call's attempt,
--test-read-hangs <file> makes the read of the build's identity never return while <file> exists,
--test-interpreter <file> the interpreter it starts the server and the fallback with,
--test-runtime-folder <folder> the first place, in a runtime folder that may come and go, beside
the folder of argument one as the second place, and
--test-middle-stays <file> keeps the child between the forwarder and its build's reader where it
lists its descriptors, as ``middle_stays`` says.
"""
import importlib.util
import os
import signal
import sys

folder, forwarder_file, arguments = sys.argv[1], sys.argv[2], sys.argv[3:]
spec = importlib.util.spec_from_file_location("_ar_seat_forwarder", forwarder_file)
forwarder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(forwarder)
forwarder.place.runtime_parent = lambda uid: os.path.dirname(folder)
forwarder.place.folder_candidates = lambda uid: (folder, folder)


def read_that_hangs(flag, read):
    """While ``flag`` exists the build's read waits for good, on a pipe whose writer it holds.

    First its process leaves a child that holds all it holds and waits as well: a read stuck in
    the kernel, which no signal ends. The child's id goes to ``flag``.pids, then the reader's to
    ``flag``.reader.
    """

    def read_or_hang(*arguments):
        if not os.path.exists(flag):
            return read(*arguments)
        held, _ = os.pipe()
        kept = os.fork()
        if kept:
            for suffix, pid in ((".pids", kept), (".reader", os.getpid())):
                with open(flag + suffix + ".part", "w") as noted:
                    noted.write(f"{pid}\\n")
                os.rename(flag + suffix + ".part", flag + suffix)
        os.read(held, 1)

    return read_or_hang


def middle_stays(noted):
    """The child between the forwarder and its reader stays where it lists its descriptors.

    It waits asleep, blocked in its open of the FIFO ``noted``.release, until the case opens that to
    write, which it does only after it has seen what the forwarder did meanwhile; then it ends. An
    alarm ends it at the long total of a case that never did. A kill by an id reaches it only where
    ``noted`` says ``killable``; else the kill leaves it, as a kill leaves a process stuck in the
    kernel until its call returns. In ``noted``.ids the forwarder notes each child it forks and each
    kill by an id, and the child that stays its own id and its parent's. The forwarder's id goes to
    ``noted``.ready once all is in place. Without that file, or where the one that stays is not a
    child of the forwarder, the hook had no place.
    """
    with open(noted) as told:
        how = told.read().strip()
    real = forwarder.children.os

    def note(line):
        with open(noted + ".ids", "a") as ids:
            ids.write(line + "\\n")

    class Stays:
        def fork(self):
            child = real.fork()
            if child and real.getpid() == forwarder_pid:
                note(f"fork {child}")
            return child

        def kill(self, pid, number):
            note(f"kill {pid} {number}")
            if how == "killable":
                real.kill(pid, number)

        def listdir(self, path):
            if real.getpid() != forwarder_pid:
                note(f"stays {real.getpid()} {real.getppid()}")
                signal.alarm(600)  # the long total: never in a case that runs
                os.close(os.open(noted + ".release", os.O_RDONLY))  # until the case opens it
                real._exit(0)
            return real.listdir(path)

        def __getattr__(self, name):
            return getattr(real, name)

    forwarder_pid = os.getpid()
    forwarder.children.os = Stays()
    with open(noted + ".ready", "w") as ready:
        ready.write(f"{forwarder_pid}\\n")


while arguments[:1] and arguments[0].startswith("--test-"):
    name, value, arguments = arguments[0], arguments[1], arguments[2:]
    if name == "--test-server-entry":
        forwarder.SERVER_FILE = value
    elif name == "--test-total-seconds":
        forwarder.DEADLINE_SECONDS = float(value)
    elif name == "--test-read-hangs":
        digest = forwarder.source_digest
        digest.runtime_source_digest = read_that_hangs(value, digest.runtime_source_digest)
    elif name == "--test-interpreter":
        sys.executable = value
    elif name == "--test-runtime-folder":
        forwarder.place.runtime_parent = lambda uid, value=value: os.path.dirname(value)
        forwarder.place.folder_candidates = lambda uid, value=value: (value, folder)
    elif name == "--test-middle-stays":
        middle_stays(value)
    else:
        sys.exit(f"unknown test argument {name}")
sys.exit(forwarder.main(arguments))
'''

# The server's entry with a short idle time: the entry's own option, set by a file of the test.
SERVER_WITH_IDLE = """\
import runpy
import sys

sys.argv += ["--idle-seconds", {idle!r}]
runpy.run_path({entry!r}, run_name="__main__")
"""

# A stand-in for the seat server's entry, for the cases in which no server comes up. It takes the
# socket as the product's entry does and then behaves as its first argument says. It writes its
# process id beside the socket, so that the test's end finds it.
SERVER_STAND_IN = """\
import importlib.util
import os
import sys
import time

behaviour, entry = sys.argv[1], sys.argv[2]
options = dict(zip(sys.argv[3::2], sys.argv[4::2], strict=True))


def note_pid():
    with open(options["--socket"][:-5] + ".pids", "a") as pids:
        pids.write(f"{os.getpid()}\\n")


if behaviour == "ends-at-once":
    sys.stderr.write("stand-in: this server cannot run\\n")
    sys.exit(1)
if behaviour == "never-listens":
    # Alive and silent, with the starter's pipe open: only the starter's time ends its wait.
    note_pid()
    time.sleep(120)
    sys.exit(0)
spec = importlib.util.spec_from_file_location("_ar_seat_serve", entry)
serve = importlib.util.module_from_spec(spec)
spec.loader.exec_module(serve)
listener = serve.publish(options["--socket"])
if listener is None:
    sys.exit(0)
os.close(int(options["--alive-fd"]))
note_pid()
if behaviour == "leaves-before-greeting":
    connection, _ = listener.accept()
    sys.stderr.write("stand-in: left before the greeting\\n")
    os.unlink(options["--socket"])
elif behaviour == "other-protocol":
    while True:
        connection, _ = listener.accept()
        connection.sendall(b'AR-SEAT-SERVER {"protocol":99,"digest":"sha256:other","pid":1}\\n')
"""


def settings_payload(root: Path) -> dict[str, Any]:
    return {
        "version": 1,
        "coordinationRoot": str(root / "ar-coordination"),
        "workspaceRoot": str(root / "workspace"),
        "repositories": {"repo-a": {}},
        "providers": {},
        "timeoutCaps": {"toolSeconds": 30, "providerSetupSeconds": 60},
        "benchmarksEnabled": False,
    }


def _task_state(stat: Path) -> str:
    try:
        return stat.read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return "X"


def alive(pid: int) -> bool:
    """Whether any thread of the process still runs.

    A killed process whose first thread is already a zombie can still have threads that are
    leaving, and its sockets stay open until the last of them is gone.
    """

    try:
        tasks = list(Path(f"/proc/{pid}/task").iterdir())
    except OSError:
        return False
    return any(_task_state(task / "stat") not in ("Z", "X") for task in tasks)


def state_of(pid: int) -> tuple[str, int] | None:
    """The state and parent of process ``pid`` as /proc lists them; ``None`` once it is reaped."""

    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except OSError:
        return None
    return fields[0], int(fields[1])


def reaped(pidfd: int) -> bool:
    """Whether the process of ``pidfd`` is reaped: a zombie still takes the signal that is none."""

    try:
        signal.pidfd_send_signal(pidfd, 0)
    except ProcessLookupError:
        return True
    return False


def threads_of(pid: int) -> int:
    """How many threads the process has, as the kernel counts them."""

    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("Threads:"):
            return int(line.split()[1])
    raise AssertionError(f"the kernel names no thread count for process {pid}")


def command_of(pid: int) -> list[str]:
    """The process's command line; empty once it has ended."""

    try:
        return os.fsdecode(Path(f"/proc/{pid}/cmdline").read_bytes()).split("\0")[:-1]
    except OSError:
        return []


# The kernel's socket diagnostics (linux/sock_diag.h, linux/unix_diag.h).
_NETLINK_SOCK_DIAG = 4
_SOCK_DIAG_BY_FAMILY = 20
_NLM_F_REQUEST, _NLM_F_DUMP = 0x1, 0x300
_NLMSG_ERROR, _NLMSG_DONE = 2, 3
_UDIAG_SHOW_RQLEN = 0x10
_UNIX_DIAG_RQLEN = 4
_TCP_ESTABLISHED = 1


def _queue_attribute(data: bytes, start: int, end: int) -> int:
    """From the attributes of one socket: the bytes it has sent that its peer has not read."""

    while start + 4 <= end:
        length, kind = struct.unpack_from("=HH", data, start)
        if kind == _UNIX_DIAG_RQLEN:
            return struct.unpack_from("=II", data, start + 4)[1]
        start += max(4, (length + 3) & ~3)
    return 0


def _unix_streams() -> dict[int, tuple[bool, int]]:
    """Each Unix stream socket by inode: whether it is connected, and what its peer has not read.

    A connection that waits in a listener's queue is connected: the kernel marks the connecting
    side so before the listener has taken it.
    """

    request = struct.pack("=BBHIIIII", socket.AF_UNIX, 0, 0, 0xFFFFFFFF, 0, _UDIAG_SHOW_RQLEN, 0, 0)
    header = struct.pack(
        "=IHHII", 16 + len(request), _SOCK_DIAG_BY_FAMILY, _NLM_F_REQUEST | _NLM_F_DUMP, 1, 0
    )
    found: dict[int, tuple[bool, int]] = {}
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, _NETLINK_SOCK_DIAG) as diag:
        diag.sendto(header + request, (0, 0))
        while True:
            data, offset = diag.recv(1 << 16), 0
            while offset < len(data):
                length, kind = struct.unpack_from("=IH", data, offset)
                if kind == _NLMSG_DONE:
                    return found
                if kind == _NLMSG_ERROR:
                    raise OSError(-struct.unpack_from("=i", data, offset + 16)[0], "sock_diag")
                sort, state, inode = struct.unpack_from("=xBBxI", data, offset + 16)
                if sort == socket.SOCK_STREAM:
                    unread = _queue_attribute(data, offset + 32, offset + length)
                    found[inode] = (state == _TCP_ESTABLISHED, unread)
                offset += (length + 3) & ~3


def _socket_inodes(pid: int) -> set[int]:
    inodes = set()
    with contextlib.suppress(OSError):
        for name in os.listdir(f"/proc/{pid}/fd"):
            with contextlib.suppress(OSError):
                target = os.readlink(f"/proc/{pid}/fd/{name}")
                if target.startswith("socket:["):
                    inodes.add(int(target[len("socket:[") : -1]))
    return inodes


def holds_connection(pid: int) -> bool:
    """Whether the process holds a connected Unix stream socket."""

    inodes, streams = _socket_inodes(pid), _unix_streams()
    return any(streams[inode][0] for inode in inodes if inode in streams)


def has_unread_bytes(pid: int) -> bool:
    """Whether the process has sent bytes on a Unix stream socket that its peer has not read."""

    inodes, streams = _socket_inodes(pid), _unix_streams()
    return any(streams[inode][1] > 0 for inode in inodes if inode in streams)


def _socket_folder_of(arguments: list[bytes]) -> bytes | None:
    """The folder of a command line's ``--socket`` argument, ``None`` without one."""

    for flag, value in itertools.pairwise(arguments):
        if flag == b"--socket":
            return os.path.dirname(value)
    return None


def in_private_folder(
    definition: dict[str, Any], launcher: Path, folder: Path, *test_arguments: str
) -> dict[str, Any]:
    """A launch's tool-server definition with the user's socket folder replaced by ``folder``.

    The command stays the interpreter and the forwarder's file with the arguments the launch
    gave them; the launcher and the test's own arguments stand between the two.
    """

    isolated, forwarder, arguments = (
        definition["args"][:2],
        definition["args"][2],
        definition["args"][3:],
    )
    assert isolated == ["-I", "-S"], definition["args"]
    return {
        **definition,
        "args": [*isolated, str(launcher), str(folder), forwarder, *test_arguments, *arguments],
    }


class Thread:
    """One thread of a seat as its harness runs it: a forwarder process and its two pipes."""

    def __init__(self, command: list[str], environment: dict[str, str]) -> None:
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
        )
        self._frames: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._next_id = 0
        self._set_aside: list[dict[str, Any]] = []
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            if line.strip():
                self._frames.put(json.loads(line))
        self._frames.put(None)

    def send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
        self.process.stdin.flush()

    def ask(self, method: str, params: dict[str, Any] | None = None) -> int:
        """Send a request and return its id without waiting for the answer."""

        self._next_id += 1
        self.send({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params or {}})
        return self._next_id

    def frame(self, seconds: float = ANSWER_SECONDS) -> dict[str, Any]:
        """The next frame the forwarder writes, of any kind."""

        if self._set_aside:
            return self._set_aside.pop(0)
        try:
            found = self._frames.get(timeout=seconds)
        except queue.Empty:
            raise AssertionError("the forwarder wrote no frame within the time") from None
        if found is None:
            raise AssertionError(f"the forwarder ended: {self.errors()}")
        return found

    def answer(self, identity: int, seconds: float = ANSWER_SECONDS) -> dict[str, Any]:
        """The answer to request ``identity``; other frames are kept for ``frame``."""

        deadline = time.monotonic() + seconds
        kept: list[dict[str, Any]] = []
        try:
            while True:
                found = self.frame(max(0.01, deadline - time.monotonic()))
                if found.get("id") == identity and "method" not in found:
                    return found
                kept.append(found)
        finally:
            self._set_aside[:0] = kept

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.answer(self.ask(method, params))

    def open(self) -> dict[str, Any]:
        """The session's opening as a harness sends it."""

        answer = self.request("initialize", OPENING)
        self.send(INITIALIZED)
        return answer

    def begin(self) -> int:
        """The session's opening sent at once, without waiting for its answer; returns its id."""

        identity = self.ask("initialize", OPENING)
        self.send(INITIALIZED)
        return identity

    def call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """A tool call's answer frame: ``result`` or ``error``."""

        return self.request("tools/call", {"name": tool, "arguments": arguments or {}})

    def server_info(self) -> dict[str, Any]:
        answer = self.call("server_info")
        assert "result" in answer, answer
        return json.loads(answer["result"]["content"][0]["text"])

    def ended(self) -> int:
        """The exit code of a forwarder that ends by itself, as a failed tool server does.

        Its end may follow two failed server starts and a plain server's start: the time is that
        of an answer, not of the hang guard.
        """

        try:
            return self.process.wait(timeout=ANSWER_SECONDS)
        except subprocess.TimeoutExpired:
            raise AssertionError("the forwarder did not end within the time") from None

    def errors(self) -> str:
        if self.process.poll() is None:
            return ""
        assert self.process.stderr is not None
        return self.process.stderr.read().decode("utf-8", "replace")[-2000:]

    def close(self) -> int:
        """Close the harness's side, as a harness does when its thread ends."""

        with contextlib.suppress(OSError):
            assert self.process.stdin is not None
            self.process.stdin.close()
        try:
            return self.process.wait(timeout=HANG_GUARD_SECONDS)
        except subprocess.TimeoutExpired:
            self.process.kill()
            raise AssertionError("the forwarder did not end when its input closed") from None

    def output_ends(self) -> None:
        """Wait until the harness reads the end of the output: no process holds it open any more.

        Frames still on their way are read past.
        """

        deadline = time.monotonic() + HANG_GUARD_SECONDS
        try:
            while self._frames.get(timeout=max(0.01, deadline - time.monotonic())) is not None:
                pass
        except queue.Empty:
            raise AssertionError("the harness did not see the end of the output") from None


class SeatWorld:
    """A settings file, a coordination root and a socket folder of one test."""

    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="ar-seat-world-"))
        # A socket path has 103 bytes: the folder is short whatever the test's own folder is.
        self.folder = Path(tempfile.mkdtemp(prefix="ars-", dir="/tmp"))
        self.settings = self.root / "settings.json"
        (self.root / "ar-coordination").mkdir()
        (self.root / "workspace" / "repo-a").mkdir(parents=True)
        self.settings.write_text(json.dumps(settings_payload(self.root)), encoding="utf-8")
        self.launcher = self.root / "forwarder_in_folder.py"
        self.launcher.write_text(LAUNCHER, encoding="utf-8")
        self.stand_in = self.root / "server_stand_in.py"
        self.stand_in.write_text(SERVER_STAND_IN, encoding="utf-8")
        # The child a stuck read leaves goes to the list of ids beside it, which ``close`` ends.
        self.reads_hang = self.folder / "reads-hang"
        self.hang_arguments: list[str] = []
        self.threads: list[Thread] = []
        self.seen_servers: set[int] = set()
        self.server_entry: list[str] = []
        self.runtime_folder: Path | None = None
        self._entries: dict[tuple[str, float], Path] = {}

    def entry_with_idle(self, forwarder: Path | str, idle: float) -> list[str]:
        """The launcher's arguments for the seat server of ``forwarder``'s build, idle after ``idle``.

        The stand-in takes its place once ``servers_do_not_come_up`` was called.
        """

        if self.server_entry:
            return self.server_entry
        entry = Path(forwarder).parent / "serve.py"
        key = (str(entry), idle)
        if key not in self._entries:
            wrapper = self.root / f"serve_with_idle_{len(self._entries)}.py"
            wrapper.write_text(
                SERVER_WITH_IDLE.format(idle=str(idle), entry=str(entry)), encoding="utf-8"
            )
            self._entries[key] = wrapper
        return ["--test-server-entry", str(self._entries[key])]

    def command(self, seat: str, *test_arguments: str, forwarder: Path = FORWARDER) -> list[str]:
        return [
            sys.executable,
            "-I",
            "-S",
            str(self.launcher),
            str(self.folder),
            str(forwarder),
            *test_arguments,
            "--seat",
            seat,
            "--config",
            str(self.settings),
        ]

    def environment(self, **more: str) -> dict[str, str]:
        """What a launch puts into the definition: the package's place, and what ``more`` adds."""

        return {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", ""),
            "PYTHONPATH": str(PACKAGE.parent),
            **more,
        }

    def thread(
        self,
        seat: str,
        *,
        idle: float = 2.0,
        total: float | None = LONG_TOTAL,
        forwarder: Path = FORWARDER,
        interpreter: Path | None = None,
        **env: str,
    ) -> Thread:
        """Start a thread of ``seat``; ``total`` replaces the forwarder's deadline, at its start
        and for a call's attempt, and ``None`` keeps the product's own.

        Once ``runtime_folder`` is set, a thread's first place is that folder, used while its
        parent exists, and this world's folder is the second place.
        """

        test_arguments = [*self.entry_with_idle(forwarder, idle), *self.hang_arguments]
        if total is not None:
            test_arguments += ["--test-total-seconds", str(total)]
        if interpreter is not None:
            test_arguments += ["--test-interpreter", str(interpreter)]
        if self.runtime_folder is not None:
            test_arguments += ["--test-runtime-folder", str(self.runtime_folder)]
        started = Thread(
            self.command(seat, *test_arguments, forwarder=forwarder), self.environment(**env)
        )
        self.threads.append(started)
        return started

    def servers_do_not_come_up(self, behaviour: str) -> None:
        """From now on a forwarder of this world starts the stand-in instead of the server."""

        wrapper = self.root / f"stand_in_{behaviour}.py"
        wrapper.write_text(
            "import runpy, sys\n"
            f"sys.argv[1:1] = [{behaviour!r}, {str(PACKAGE / 'mcp' / 'seat' / 'serve.py')!r}]\n"
            f"runpy.run_path({str(self.stand_in)!r}, run_name='__main__')\n",
            encoding="utf-8",
        )
        self.server_entry = ["--test-server-entry", str(wrapper)]

    def build_copy(self) -> Path:
        """A second copy of the package, which a test changes to make another build of it."""

        copy = self.root / "build" / "agents_remember"
        shutil.copytree(PACKAGE, copy, ignore=shutil.ignore_patterns("__pycache__"))
        return copy

    def socket_path(self, seat: str) -> str:
        """The socket of ``seat``'s server of the installed build in this world's folder."""

        digest = source_digest.runtime_source_digest(PACKAGE)
        assert digest is not None
        return place.socket_path(str(self.folder), seat, str(self.settings), digest)

    @contextlib.contextmanager
    def lock_held(self) -> Iterator[None]:
        """Hold the socket folder's lock as a forwarder does while it starts a server."""

        descriptor = place.open_lock(str(self.folder))
        try:
            assert place.try_lock(descriptor), "nothing else holds the lock of a test's folder"
            yield
        finally:
            os.close(descriptor)

    def reads_can_hang(self) -> None:
        """From now on a thread's reads of the build never return while the file ``reads_hang``
        exists."""

        self.hang_arguments = ["--test-read-hangs", str(self.reads_hang)]

    def stuck_reader(self) -> tuple[int, int]:
        """The ids of a thread's reader stuck in its read of the build and of the child it left."""

        noted = Path(f"{self.reads_hang}.reader")
        wait_until(noted.exists, "a read of the build to be stuck")
        return int(noted.read_text()), int(Path(f"{self.reads_hang}.pids").read_text())

    def seat_servers(self) -> list[int]:
        """The live processes started as a seat's server on a socket of this world's folder.

        Found by their command line, so a server that ended before it wrote its entry in the list
        of running servers, or never wrote one, is found as well.
        """

        found = []
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                arguments = Path(f"/proc/{name}/cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            if _socket_folder_of(arguments) == os.fsencode(self.folder) and alive(int(name)):
                found.append(int(name))
        return found

    def files(self) -> set[str]:
        return set(os.listdir(self.folder))

    def sockets(self) -> list[str]:
        return sorted(name for name in self.files() if name.endswith(".sock"))

    def records(self) -> list[dict[str, Any]]:
        """The entries of the list of running servers, as the servers wrote them."""

        folder = self.root / "ar-coordination" / "runtime" / "servers"
        found = []
        for path in sorted(folder.glob("*.json")):
            with contextlib.suppress(OSError, ValueError):
                found.append(json.loads(path.read_text(encoding="utf-8")))
        for record in found:
            self.seen_servers.add(int(record["pid"]))
        return found

    def serving_lines(self) -> list[dict[str, Any]]:
        path = self.root / "ar-coordination" / "logs" / "seat-serving.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def note_server(self, pid: int) -> int:
        self.seen_servers.add(pid)
        return pid

    def wait_gone(self, pid: int, what: str) -> None:
        wait_until(lambda: not alive(pid), what)

    def close(self) -> None:
        """End what the test started: its forwarders, every server it has seen, then the pipes.

        A thread's output is closed last: closing it waits for its reader, which waits until no
        process holds the other end, as a process the forwarder left with it may.
        """

        for thread in self.threads:
            if thread.process.poll() is None:
                thread.process.kill()
            thread.process.wait()
        self.records()
        for listed in self.folder.glob("*.pids"):
            self.seen_servers.update(int(line) for line in listed.read_text().split())
        self.seen_servers.update(self.seat_servers())
        for pid in self.seen_servers:
            if alive(pid):
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
        for thread in self.threads:
            for stream in (thread.process.stdin, thread.process.stdout, thread.process.stderr):
                with contextlib.suppress(OSError):
                    if stream is not None:
                        stream.close()
        shutil.rmtree(self.folder, ignore_errors=True)
        shutil.rmtree(self.root, ignore_errors=True)
