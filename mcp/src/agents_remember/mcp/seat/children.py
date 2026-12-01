"""The forwarder's child processes, none of which it waits for past its deadline.

A child that only starts something and leaves at once is reaped within the time, or ended once
just before the deadline and reaped when its end comes, off the start's path (``reap``). At most
one child per start, one that outlived its kill until the deadline, can be left when the
fallback replaces the forwarder by an exec; it stays with the fallback process until that ends.
The build's identity is read by a grandchild of its own (``read_identity``): a read of the
build's files can hang, and neither a thread nor a signal takes a process out of every hanging
read; the forwarder's fallback, an exec, would even wait for a thread stuck in one. The reader
keeps no descriptor it inherited but its answer's pipe, whatever the limits, and at the deadline
it is signalled only through a pidfd proven to name it, never by an id that may name another
process by then: the child between the two keeps the reader's id taken while the pidfd is opened.

Standard library only: the forwarder loads this file by its path. The forwarder runs without
threads, so a fork copies no lock that another thread holds.
"""

import contextlib
import os
import select
import signal
import time

# The reader's answer is waited for in slices of at most this: the kernel may end a wait on a pipe
# late by a thousandth of its length (15 ms of a 15 s wait), and a short slice keeps that below a
# millisecond, so the deadline is kept to within it.
SLICE_SECONDS = 0.5
# Where a process lists its own open descriptors, whatever the limits: Linux, then macOS.
DESCRIPTOR_LISTINGS = ("/proc/self/fd", "/dev/fd")
# A child still there this long before the deadline is ended by its id: the rest of the time is
# for its end to come, so that only a child the kernel holds past it is handed over.
KILL_SECONDS = 0.1
# Children ended at the deadline whose end had not come by it: each is reaped when it comes
# (``_sweep``), never waited for on the start's path and never signalled again.
_handed_over: set[int] = set()
# The end of children (SIGCHLD) as this process inherited it, for the program it may become.
_inherited: list = [signal.SIG_DFL]


class NotRead(Exception):
    """The reader gave no identity: the text says why."""


def descriptor_limit() -> int:
    """One past the highest descriptor number a child closes when it drops what it inherited."""

    try:
        limit = os.sysconf("SC_OPEN_MAX")
    except (OSError, ValueError):
        limit = -1
    return limit if 0 < limit <= 1 << 20 else 1 << 16


def own_children() -> None:
    """At this process's entry: each child its own until it reaps it, the inherited setting noted.

    With the end of children (SIGCHLD) ignored, the system would reap them itself and free their
    ids; the default keeps each. What was inherited is set back for an exec (``leave_children``).
    """

    _inherited[0] = signal.signal(signal.SIGCHLD, signal.SIG_DFL)


def leave_children() -> None:
    """Right before this process becomes another program: the end of children as it inherited it.

    What has ended of the handed-over children is reaped first. One whose end has not come stays
    with that program: where it inherited the end of children ignored, the system reaps it.
    """

    _sweep()
    signal.signal(signal.SIGCHLD, _inherited[0])


def reap(child: int, deadline: float) -> bool:
    """Wait for ``child``, which leaves at once, no longer than until ``deadline``; whether it left.

    A child still there ``KILL_SECONDS`` before the deadline is ended by its id, once: it is this
    process's own child and not reaped yet, so its id names it alone. It is waited for until the
    deadline, without blocking; a child stuck in the kernel ends only when its call returns, so one
    not gone by then is handed over (``_hand_over``) and not waited for.
    """

    killed = False
    while not os.waitpid(child, os.WNOHANG)[0]:
        now = time.monotonic()
        if now >= deadline - KILL_SECONDS and not killed:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child, signal.SIGKILL)
            killed = True
        if now >= deadline:
            _hand_over(child)
            return False
        time.sleep(min(0.001, deadline - now))
    return not killed


def _hand_over(child: int) -> None:
    """Reap ``child`` when its end comes, as the system reports the end of a child."""

    _handed_over.add(child)
    signal.signal(signal.SIGCHLD, _sweep)
    _sweep()  # its end may have come before the end of a child was handled


def _sweep(*_reported: object) -> None:
    """Reap each handed-over child whose end has come; after the last, the default again.

    It only waits with ``WNOHANG``, and signals nothing. In a fork of this process, which copied the
    set, the children are not its own: nothing to reap there.
    """

    for child in tuple(_handed_over):
        try:
            ended = os.waitpid(child, os.WNOHANG)[0]
        except ChildProcessError:
            ended = child
        if ended:
            _handed_over.discard(child)
    if not _handed_over:
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)


def read_identity(read, late: type[BaseException], deadline: float) -> str:
    """The identity ``read()`` returns, read by a grandchild that this process never waits for.

    The reader keeps nothing of this process but the pipe it answers through, and it is no child of
    this process. The child between the two answers the reader's id and keeps the reader unreaped
    until this process has taken a pidfd of it or declined one; then that child leaves and is
    reaped, by the deadline at the latest (``_release``). This process reads the pipe for the time
    left. At the deadline it ends the reader through that pidfd without waiting for it; without one
    it sends no signal, and the reader ends when it finds its pipe closed. What the reader would
    still answer is never read. ``late`` is what ``read`` raises once the deadline has passed.
    ``NotRead`` when the reader cannot start, finds no identity or does not answer in time.
    """

    reading, writing = os.pipe()
    waiting, release = os.pipe()
    try:
        middle = os.fork()
    except OSError as error:
        for descriptor in (reading, writing, waiting, release):
            os.close(descriptor)
        raise NotRead(f"the build's reader could not be started: {error}") from None
    if not middle:
        _run_middle((reading, writing), (waiting, release), read, late)
    os.close(writing)
    os.close(waiting)
    answer = _Answer(reading, deadline)
    pidfds: list[int] = []
    try:
        try:
            # Its answer is waited for until the intermediate's end, if it must be ended, has the
            # rest of the time to come.
            answer.until(
                "reader",
                "the build's reader could not be started within the time",
                deadline - KILL_SECONDS,
            )
            pidfds.extend(_pidfd_of(answer.words.get("reader", ""), middle))
        finally:
            _release(middle, release, bool(pidfds), deadline)
        answer.until(None, "the build's source was not read within the time")
    except NotRead:
        for pidfd in pidfds:
            with contextlib.suppress(OSError):  # gone by now: nothing to end
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
        raise
    finally:
        for descriptor in (reading, *pidfds):
            os.close(descriptor)
    return _identity_in(answer.words)


class _Answer:
    """The lines on the reader's pipe as far as they have come, by their first word."""

    def __init__(self, reading: int, deadline: float) -> None:
        self.reading = reading
        self.deadline = deadline
        self.words: dict[str, str] = {}
        self.ended = False
        self._received = b""

    def until(self, word: str | None, late: str, ending: float | None = None) -> None:
        """Read until ``word`` has come, or until the pipe's end with ``None``.

        ``NotRead(late)`` at the deadline, or at ``ending`` before it.
        """

        limit = self.deadline if ending is None else ending
        while not self.ended and word not in self.words:
            remaining = limit - time.monotonic()
            if remaining <= 0:
                raise NotRead(late)
            if not select.select([self.reading], [], [], min(remaining, SLICE_SECONDS))[0]:
                continue
            chunk = os.read(self.reading, 4096)
            self.ended = not chunk
            *lines, self._received = (self._received + chunk).split(b"\n")
            for line in lines:
                key, _, value = line.decode("ascii", "replace").partition(" ")
                self.words[key] = value


def _pidfd_of(pid: str, middle: int) -> list[int]:
    """A pidfd of the reader ``pid``, proven to name it; none where that cannot be, or it has ended.

    The child between, ``middle``, keeps the reader's id taken until this has returned: it never
    waits for the reader, so even an ended reader keeps its id. The pidfd is kept only if what it
    names is ``middle``'s child, as /proc lists it, and still running after that was read; a reader
    that has ended needs no signal. None where the system has no pidfds (macOS) or refuses one.
    """

    opened = getattr(os, "pidfd_open", None)
    if opened is None or not pid.isdigit():
        return []
    try:
        pidfd = opened(int(pid))
    except OSError:
        return []
    # The parent is read after the pidfd was opened; the process it names still running after that
    # had the id throughout, so the parent read was its own.
    if _parent_of(pid) == middle and not select.select([pidfd], [], [], 0)[0]:
        return [pidfd]
    os.close(pidfd)
    return []


def _parent_of(pid: str) -> int:
    """The id of the parent of process ``pid`` as /proc lists it; 0 where it lists none."""

    try:
        with open(f"/proc/{pid}/stat", "rb") as stat:
            return int(stat.read().rpartition(b")")[2].split()[1])
    except (OSError, IndexError, ValueError):
        return 0


def _release(middle: int, release: int, acquired: bool, deadline: float) -> None:
    """Tell the child between that the reader's pidfd was ``acquired`` or declined, and reap it.

    It leaves on the byte, or on the end of the pipe where the byte cannot be sent. Still there at
    the deadline, it is ended by its id and reaped: it is this process's own child, not reaped yet.
    """

    with contextlib.suppress(OSError):  # it has left already: nothing to tell
        os.write(release, b"y" if acquired else b"n")
    os.close(release)
    reap(middle, deadline)


def _identity_in(answer: dict[str, str]) -> str:
    """The identity in the reader's ``answer``; ``NotRead`` with the cause when there is none."""

    if "refused" in answer:
        raise NotRead(f"the build's reader could not be started: {answer['refused']}")
    if "reader" not in answer:
        raise NotRead("the build's reader could not be started")
    if "late" in answer:
        raise NotRead("the build's source was not read within the time")
    if "identity" not in answer:
        raise NotRead("the build's source could not be read")
    return answer["identity"]


def _close_inherited(*keep: int) -> str:
    """Close every open descriptor above 2 but ``keep``; why not, where no listing names them.

    The system's listing names every open descriptor, whatever the limits: /proc/self/fd on Linux,
    /dev/fd on macOS. Where there is neither, nothing is closed and the reader must not read.
    """

    for listing in DESCRIPTOR_LISTINGS:
        try:
            listed = [int(name) for name in os.listdir(listing)]
        except (OSError, ValueError):
            continue
        for descriptor in listed:
            if descriptor > 2 and descriptor not in keep:
                with contextlib.suppress(OSError):  # the listing's own descriptor, closed by now
                    os.close(descriptor)
        return ""
    return f"no listing of its open descriptors ({' or '.join(DESCRIPTOR_LISTINGS)})"


def _run_middle(
    answer: tuple[int, int], held: tuple[int, int], read, late: type[BaseException]
) -> None:
    """In this process's child, the child between: start the reader and hold its id until released.

    It drops what it inherited before it starts the reader: its three streams become the null
    device, and it closes every other descriptor but the answer's pipe and the one it waits on.
    Where it cannot list its descriptors it starts no reader, and answers why. It answers the
    reader's id as its own fork returned it, then waits for one thing only: this process's byte, or
    the end of that pipe; then it leaves at once. Until then the reader is its child, which it never
    waits for, so the reader's id stays taken even after the reader has ended.
    """

    reading, writing = answer
    waiting, release = held
    try:
        os.close(reading)
        os.close(release)
        null = os.open(os.devnull, os.O_RDWR)
        for stream in (0, 1, 2):
            os.dup2(null, stream)
        refused = _close_inherited(writing, waiting)
        if refused:
            os.write(writing, f"refused {refused}\n".encode())
            return
        # Where the end of a child is ignored, the system reaps it at once and frees its id: the
        # default, whatever this child inherited.
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        reader = os.fork()
        if not reader:
            os.close(waiting)
            _run_reader(writing, read, late)
        os.write(writing, b"reader %d\n" % reader)
        os.close(writing)
        os.read(waiting, 1)
    finally:
        os._exit(0)


def _run_reader(writing: int, read, late: type[BaseException]) -> None:
    """In the child between's child, the reader: answer the identity, ``none`` or ``late``.

    It holds the three null streams and the pipe's end, all set before it reads.
    """

    try:
        try:
            identity = read()
        except late:
            os.write(writing, b"late\n")
        else:
            os.write(writing, f"identity {identity}\n".encode() if identity else b"none\n")
    finally:
        os._exit(0)
