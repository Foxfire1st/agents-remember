"""The stdio forwarder a harness starts for one thread of a seat.

usage: python -I -S forwarder.py --seat <agent id> --config <settings file>

It joins its thread to the seat's one tool server, which listens on a Unix socket, and copies the
tool session's frames between its standard streams and that server. If no server answers it
starts one, detached from the harness and the host, and joins it. If that fails within a stated
time, its process becomes the full tool server on its own streams (the fallback), as a seat is
served without a forwarder.

When its server is lost in mid-session it starts or joins a new one and opens the session again by
itself: a call that was in flight gets an error that says so, and the next call answers.

It is run by its file path with the standard library only and loads the three modules it shares
with the product, and its own ``children.py`` and ``binding.py``, by their paths, so a thread's
start costs an interpreter start and a few small files, not the product. It starts no thread.
"""

import contextlib
import importlib.util
import json
import os
import select
import signal
import socket
import sys
import time

STARTED = time.monotonic()
HERE = os.path.dirname(os.path.abspath(__file__))
PACKAGE = os.path.dirname(os.path.dirname(HERE))


def _load(name, folder=HERE):
    """A module loaded by its path: the product's packages stay unimported."""

    path = os.path.join(folder, f"{name}.py")
    spec = importlib.util.spec_from_file_location(f"_ar_seat_{name}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"{path} cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


place = _load("place")
wire = _load("wire")
children = _load("children")
binding = _load("binding")
source_digest = _load("source_digest", os.path.join(PACKAGE, "kernel"))

SERVER_FILE = os.path.join(HERE, "serve.py")
PLAIN_MODULE = "agents_remember.mcp"
# The bound: the fallback starts 15 s after this process's start at the latest, whatever path the
# order took, and in mid-session each call's one attempt to reach a server ends within 15 s. That
# leaves a full server's own start inside every harness's limit for a tool server. This process's
# own deadline is set half a second inside the bound, for what follows the look at it (ending the
# build's reader, entering the fallback or answering the call): 14.5 s after this process's start,
# and in mid-session after the attempt's start, before the build's identity is read again. Every
# step that can wait gets the time left until it: reading the build's identity, joining, the
# folder's lock, clearing dead sockets, starting a server, its greeting and this process's answer.
DEADLINE_SECONDS = 14.5
# A started server takes its socket before it loads the product: within this, or it has failed.
BIND_SECONDS = 5.0
TIME_OVER = "no server of this seat could be joined within the time"
CONNECT_SECONDS = 1.0
FLUSH_SECONDS = 1.0
# After the harness closed its side, the server's last answers are copied this long at most.
DRAIN_SECONDS = 2.0
STARTS_PER_ATTEMPT = 2
# A direction whose reader is slower than its writer is read no further beyond this.
BUFFER_BYTES = 8 * 1024 * 1024
REASON_CHARACTERS = 400


class _Busy:
    """A listener is at the socket and does not take a connection at this moment."""


BUSY = _Busy()
TOOLS_CHANGED = b'{"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n'


class NoServer(Exception):
    """No server of this seat and build could be joined or started; the text is the cause."""


class OtherProtocol(NoServer):
    """The server of the installed build speaks another forwarder protocol than this process."""


class Seat:
    """What this forwarder serves and where its server is found."""

    def __init__(self, options):
        self.seat = options["--seat"]
        self.settings = os.path.abspath(options["--config"])
        self.digest = None
        self.folder = None
        self.path = None
        # The same seat and build's socket in the other place, where a server may have started
        # before the place changed; looked in, never started in.
        self.elsewhere = None
        self.binding_info = None

    def locate(self, deadline):
        """Read the build's identity and name the socket; again after a loss, since both may change."""

        try:
            digest = children.read_identity(
                lambda: source_digest.runtime_source_digest(PACKAGE, deadline),
                source_digest.TimeOver,
                deadline,
            )
        except children.NotRead as error:
            raise NoServer(str(error)) from None
        try:
            folder = place.socket_folder()
            path = place.socket_path(folder, self.seat, self.settings, digest)
            other = place.other_folder(folder)
            elsewhere = (
                None
                if other is None
                else place.socket_path(other, self.seat, self.settings, digest)
            )
        except place.NoSocketFolder as error:
            raise NoServer(str(error)) from error
        self.digest, self.folder, self.path, self.elsewhere = digest, folder, path, elsewhere


def time_left(deadline, longest=None):
    """How long a step may wait: ``longest`` at most and never past ``deadline``.

    ``NoServer`` once the deadline has passed: no step starts after it.
    """

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise NoServer(TIME_OVER)
    return remaining if longest is None else min(longest, remaining)


def pause(deadline, seconds):
    """Wait before a retry, never past ``deadline``: ``NoServer`` when no time is left for one."""

    time.sleep(time_left(deadline, seconds))
    time_left(deadline)


def try_connect(path, deadline):
    """A connection to the socket at ``path``; ``None`` when nothing listens there; ``BUSY`` when a
    listener does not take it at this moment. ``NoServer`` when the socket cannot be used at all."""

    link = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        link.settimeout(time_left(deadline, CONNECT_SECONDS))
    except NoServer:
        link.close()
        raise
    try:
        link.connect(path)
    except (FileNotFoundError, ConnectionRefusedError, NotADirectoryError):
        link.close()
        return None
    except (BlockingIOError, TimeoutError, InterruptedError):
        # A listener whose queue is full: it takes the connection a moment later.
        link.close()
        return BUSY
    except OSError as error:
        link.close()
        raise NoServer(f"the seat's socket cannot be joined: {error}") from error
    return link


def refuses(path, timeout):
    """Whether the socket at ``path`` refuses a connection: no live server is behind it."""

    link = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    link.settimeout(timeout)
    try:
        link.connect(path)
    except ConnectionRefusedError:
        return True
    except OSError:
        return False
    finally:
        link.close()
    return False


def read_line(link, deadline, data=b""):
    """One line from ``link`` and what followed it; ``None`` when the peer closed first."""

    while b"\n" not in data:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        link.settimeout(remaining)
        try:
            chunk = link.recv(65536)
        except TimeoutError:
            raise
        except OSError:
            return None
        if not chunk:
            return None
        data += chunk
    line, _, rest = data.partition(b"\n")
    return line, rest


def join(seat, deadline):
    """A connection to the seat's server in the place a start would use, else in the other one.

    ``None`` when no server listens in either; ``BUSY`` when one does and takes no connection at
    this moment. A socket in the other place that cannot be used is no server of this seat.
    """

    link = try_connect(seat.path, deadline)
    if link is not None or seat.elsewhere is None:
        return link
    try:
        return try_connect(seat.elsewhere, deadline)
    except NoServer:
        time_left(deadline)  # past the deadline the attempt is over; otherwise nothing is there
        return None


def take_lock(folder, deadline):
    """The folder's lock: one forwarder at a time clears dead sockets and starts a server."""

    try:
        descriptor = place.open_lock(folder)
    except OSError as error:
        raise NoServer(f"the socket folder's lock cannot be opened: {error}") from error
    try:
        while not place.try_lock(descriptor):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NoServer("the socket folder's lock was not free within the time")
            time.sleep(min(0.02, remaining))
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def fold_log(seat):
    """Put what an earlier server of this seat and build left in the error log into the crash log.

    The caller holds the folder's lock and found no socket of this seat, so the log is a failed
    server's, whatever its age. The file is emptied and stays: a server that is still coming up
    behind it keeps writing to the same file as the one started next.
    """

    log = place.log_path(seat.path)
    place.keep_tail(seat.folder, log)
    with contextlib.suppress(OSError):
        os.truncate(log, 0)


def spawn(seat, deadline):
    """Start the seat's server, detached from this process and from its harness.

    The server is started by a child that leaves at once, so it is no descendant of this
    forwarder: a harness that ends a thread's whole process tree does not end the seat's server.
    Returns the read end of a pipe that reads end-of-file once the server's process has ended.
    """

    reading, writing = os.pipe()
    command = server_command(seat, writing)
    try:
        starter = os.fork()
    except OSError:
        os.close(reading)
        os.close(writing)
        raise
    if starter:
        os.close(writing)
        try:
            reap_starter(starter, deadline)
        except BaseException:
            os.close(reading)
            raise
        return reading
    try:
        os.setsid()
        null = os.open(os.devnull, os.O_RDONLY)
        log = os.open(place.log_path(seat.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.dup2(null, 0)
        os.dup2(log, 1)
        os.dup2(log, 2)
        # Nothing of the harness's goes along: only the three streams above and the pipe's end.
        os.closerange(3, writing)
        os.closerange(writing + 1, children.descriptor_limit())
        os.set_inheritable(writing, True)
        if os.fork() == 0:
            os.execv(command[0], command)
    finally:
        os._exit(0)


def server_command(seat, alive_fd):
    """The command of ``seat``'s server: this build's entry, run by its path, on the seat's socket.

    ``alive_fd`` is the pipe's end the server keeps open while it lives.
    """

    return [
        sys.executable,
        "-P",
        SERVER_FILE,
        "--config",
        seat.settings,
        "--seat",
        seat.seat,
        "--socket",
        seat.path,
        "--alive-fd",
        str(alive_fd),
    ]


def reap_starter(starter, deadline):
    """Wait for the starter child, which leaves at once; past ``deadline`` it is ended.

    The starter never runs the server's program: ending it ends no server, and a server it
    started already goes on by itself.
    """

    if not children.reap(starter, deadline):
        raise NoServer("the seat's server could not be started within the time")


def _log_end(seat):
    """The last line a server that failed to start wrote, for the cause."""

    try:
        with open(place.log_path(seat.path), "rb") as stream:
            stream.seek(max(0, stream.seek(0, os.SEEK_END) - 2048))
            lines = stream.read().decode("utf-8", "replace").strip().splitlines()
    except OSError:
        return ""
    return f": {lines[-1][:200]}" if lines else ""


def wait_published(seat, alive, limit):
    """Until the started server's socket is there. ``NoServer`` when its process ends first."""

    while not os.path.lexists(seat.path):
        remaining = limit - time.monotonic()
        if remaining <= 0:
            raise NoServer("the seat's server did not listen within the time")
        ended, _, _ = select.select([alive], [], [], min(0.02, remaining))
        if ended:
            if os.path.lexists(seat.path):
                return  # another server of this seat took the socket first, and ours left
            raise NoServer("the seat's server ended before it listened" + _log_end(seat))


def start_server(seat, deadline):
    """Under the folder's lock: join a server that came up meanwhile, or start one.

    Returns a connection when a server answered under the lock, else ``None`` once the server
    this call started has put its socket in place.
    """

    lock = take_lock(seat.folder, deadline)
    try:
        link = join(seat, deadline)
        if link is not None:
            return None if isinstance(link, _Busy) else link
        place.sweep(seat.folder, deadline, refuses)
        fold_log(seat)
        time_left(deadline, BIND_SECONDS)  # no start begins after the deadline
        try:
            alive = spawn(seat, deadline)
        except OSError as error:
            raise NoServer(f"the seat's server could not be started: {error}") from error
        try:
            wait_published(seat, alive, min(deadline, time.monotonic() + BIND_SECONDS))
        finally:
            os.close(alive)
        return None
    finally:
        os.close(lock)


def _greeted(seat, link, deadline):
    """The rest of the stream after a matching greeting; ``None`` when the server closed first."""

    try:
        opened = read_line(link, deadline)
    except TimeoutError:
        link.close()
        raise NoServer("the seat's server did not greet within the time") from None
    if opened is None:
        link.close()
        return None
    fields = wire.read_opening(opened[0], wire.GREETING_WORD)
    if fields is None:
        link.close()
        raise NoServer("the process on the seat's socket is not a seat server")
    if fields.get("protocol") != wire.PROTOCOL_VERSION:
        link.close()
        raise OtherProtocol(
            f"its server speaks forwarder protocol {fields.get('protocol')}, "
            f"this thread {wire.PROTOCOL_VERSION}"
        )
    if fields.get("digest") != seat.digest:
        link.close()
        raise NoServer(f"the server on the seat's socket runs build {fields.get('digest')}")
    seat.binding_info = fields.get("bindingInfo")
    return opened[1]


def open_link(seat, deadline, reason, lost_digest=None):
    """A greeted connection to this seat's server of this build, and what followed its greeting.

    The order: join, in the place a start would use and then in the other one; if nothing
    listens, start a server in the first under the folder's lock and join it; a server that ends
    before it greets gets one more round. ``NoServer`` when that fails or the deadline passes.
    """

    starts = 0
    while True:
        link = join(seat, deadline)
        if link is None:
            if starts >= STARTS_PER_ATTEMPT:
                raise NoServer("the seat's server ended before it greeted, twice" + _log_end(seat))
            link = start_server(seat, deadline)
            starts += 1
        if link is None or isinstance(link, _Busy):
            pause(deadline, 0.02)
            continue
        rest = _greeted(seat, link, deadline)
        if rest is None:
            pause(deadline, 0.05)  # it was ending, or it died: look again
            continue
        try:
            link.settimeout(time_left(deadline))
            link.sendall(wire.hello(reason, lost_digest))
        except NoServer:
            link.close()
            raise
        except OSError:
            link.close()
            pause(deadline, 0.05)  # it died after its greeting, or did not read it: look again
            continue
        link.settimeout(None)
        return link, rest


def fall_back(seat, reason):
    """Become the full tool server on this process's own streams. Returns only when that fails."""

    cause = " ".join(reason.split())[:REASON_CHARACTERS]
    command = [
        sys.executable,
        "-P",
        "-m",
        PLAIN_MODULE,
        "--config",
        seat.settings,
        "--fallback-reason",
        cause,
        "--fallback-seat",
        seat.seat,
    ]
    try:
        # The fallback runs with the end of children as this process inherited it.
        children.leave_children()
        os.execv(command[0], command)
    except OSError as error:
        sys.stderr.write(
            f"seat forwarder: {cause}; the full tool server could not be started either: {error}\n"
        )
    return 1


def _key(identity):
    return json.dumps(identity, sort_keys=True)


def _parts(line):
    """The JSON-RPC messages of one frame; nothing for a frame that is not JSON."""

    try:
        message = json.loads(line)
    except ValueError:
        return []
    found = message if isinstance(message, list) else [message]
    return [part for part in found if isinstance(part, dict)]


class Session:
    """One thread's tool session, kept across a lost server."""

    def __init__(self, seat, link, rest, registration=None):
        self.seat = seat
        self.link = link
        self.registration = registration
        self.from_server = rest
        self.from_harness = b""
        self.to_harness = bytearray()
        self.to_server = bytearray()
        self.calls = {}  # requests of the harness without an answer yet
        self.frames = {}  # for each of them: where its frame began in the stream to the server
        self.queued = 0  # bytes put into the stream to this server
        self.passed = 0  # bytes of them the server's socket has taken
        self.asked = set()  # requests of the server the harness has not answered yet
        self.dropped = set()  # requests of a lost server: their answers go nowhere
        self.opening = None  # the harness's initialize frame, sent again to a new server
        self.opening_key = None
        self.opened = None  # its initialized notice
        self.greeted = False  # the harness has the answer to its initialize
        self.unusable = None  # the build whose server this process cannot talk to
        self.served = seat.digest  # the build of the server this session was last open on
        self.source, self.sink = 0, 1  # the harness's side: this process's standard streams
        self.harness_open = True
        self.harness_gone = False  # the harness no longer reads: nothing more is written to it

    # -- the session's opening, again on a new server ------------------------------------------

    def reopen(self):
        """Join or start the seat's server of the installed build and open the session on it.

        Returns whether that server runs another build than the one that served this session
        last. ``NoServer`` for every way the attempt can fail: the caller answers the calls that
        wait, and the next call makes a new attempt.
        """

        try:
            return self._reopen()
        except OSError as error:
            raise NoServer(f"the attempt failed: {error}") from error

    def _reopen(self):
        # The attempt's time runs from here: reading the build's identity again is part of it.
        deadline = time.monotonic() + DEADLINE_SECONDS
        self.seat.locate(deadline)
        if self.seat.digest == self.unusable:
            raise OtherProtocol(f"build {self.seat.digest}")
        # Compared with the build that served this session last, not with the one an earlier
        # attempt looked for: an attempt that failed has moved nothing and told nobody.
        lost = self.served if self.served != self.seat.digest else None
        try:
            link, rest = open_link(self.seat, deadline, wire.OPENED_AFTER_LOSS, lost)
        except OtherProtocol:
            self.unusable = self.seat.digest
            raise
        try:
            rest = self._replay(link, rest, deadline)
        except (NoServer, OSError):
            link.close()
            raise NoServer("the new server did not answer the session's opening") from None
        link.setblocking(False)
        self.link, self.from_server, self.served = link, rest, self.seat.digest
        if self.registration is not None:
            self.registration.refresh(self.seat.binding_info)
        if lost is not None and self.greeted:
            self.to_harness += TOOLS_CHANGED
        self._feed_server(b"")
        return lost is not None

    def _replay(self, link, rest, deadline):
        if self.opening is None or self.opening_key is None:
            return rest
        link.settimeout(time_left(deadline))
        link.sendall(self.opening + b"\n")
        if not self.greeted:
            # The harness still waits for this answer: it goes to the harness when it comes.
            self.calls[self.opening_key] = json.loads(self.opening_key)
            self.frames[self.opening_key] = (0, self.opening)
            return rest
        while True:
            got = read_line(link, deadline, rest)
            if got is None:
                raise OSError("closed")
            line, rest = got
            if self._answers_opening(line):
                break
            self.server_frame(line)
        if self.opened is not None:
            # The wait for the answer has used up some of the time: the notice gets what is left.
            link.settimeout(time_left(deadline))
            link.sendall(self.opened + b"\n")
        return rest

    def _answers_opening(self, line):
        return any(
            "method" not in part and _key(part.get("id")) == self.opening_key
            for part in _parts(line)
        )

    # -- a lost server --------------------------------------------------------------------------

    def lost(self):
        """The server's side closed under the open session."""

        opening_key = self.opening_key
        opening_waits = opening_key is not None and opening_key in self.calls and not self.greeted
        unsent, in_flight = self._waiting()
        self._drop_link()
        self.calls.clear()
        self.frames.clear()
        if not unsent and not in_flight and not opening_waits:
            return  # nothing waits for an answer: the next call opens the session again
        try:
            moved = self.reopen()
        except NoServer as error:
            if opening_key is not None and opening_waits:
                in_flight.append(json.loads(opening_key))
                # The harness has its answer to this opening: a later one opens the session anew.
                self.opening = self.opening_key = self.opened = None
            self._answer(in_flight, wire.ERROR_SERVER_RESTARTED, wire.lost_message(str(error)))
            self._refuse([identity for identity, _ in unsent], error)
            return
        text = wire.other_build_message(self.seat.digest) if moved else wire.restarted_message()
        self._answer(in_flight, wire.ERROR_SERVER_RESTARTED, text)
        for line in dict.fromkeys(line for _, line in unsent):
            # No byte of these reached the lost server, so they did not run: they go to the new one.
            self.harness_frame(line)

    def _waiting(self):
        """The calls without an answer: those the lost server never got, and those it may have."""

        unsent, in_flight = [], []
        for key, identity in self.calls.items():
            if key == self.opening_key and not self.greeted:
                continue  # the session's opening is sent again with the session
            began, line = self.frames[key]
            if began >= self.passed:
                unsent.append((identity, line))
            else:
                in_flight.append(identity)
        return unsent, in_flight

    def _answer(self, identities, code, text):
        for identity in identities:
            self.to_harness += wire.error_answer(identity, code, text)

    def _refuse(self, identities, error):
        """Answer calls that were not sent and cannot be: no server is reachable."""

        if isinstance(error, OtherProtocol):
            code, text = wire.ERROR_RELOAD_SEAT, wire.reload_message(str(error))
        else:
            code, text = wire.ERROR_SERVER_UNREACHABLE, wire.unreachable_message(str(error))
        self._answer(identities, code, text)

    def _drop_link(self):
        if self.link is not None:
            self.link.close()
        self.link = None
        self.from_server = b""
        self.to_server.clear()
        self.queued = self.passed = 0
        self.dropped |= self.asked
        self.asked.clear()

    # -- frames ---------------------------------------------------------------------------------

    def harness_frame(self, line):
        """One frame from the harness: note it and pass it on, to a new server if the old is gone."""

        parts = _parts(line)
        requests = [part for part in parts if "method" in part and "id" in part]
        if self.link is None and not self._reached(requests):
            return
        answers = [part for part in parts if "method" not in part and "id" in part]
        if answers and all(_key(part["id"]) in self.dropped for part in answers):
            self.dropped -= {_key(part["id"]) for part in answers}
            return
        for part in parts:
            self._note_from_harness(part, line)
        self.to_server += line + b"\n"
        self.queued += len(line) + 1

    def _reached(self, requests):
        """With no server joined: reach one for a call; a notice or an answer goes nowhere."""

        if not requests:
            return False
        try:
            self.reopen()
        except NoServer as error:
            self._refuse([part["id"] for part in requests], error)
            return False
        return True

    def _note_from_harness(self, part, line):
        method = part.get("method")
        if method is None:
            self.asked.discard(_key(part.get("id")))
        elif "id" in part:
            key = _key(part["id"])
            self.calls[key] = part["id"]
            self.frames[key] = (self.queued, line)
            if method == "initialize":
                self.opening, self.opening_key, self.greeted = line, key, False
        elif method == "notifications/initialized":
            self.opened = line

    def server_frame(self, line):
        """One frame from the server: note it and pass it on."""

        for part in _parts(line):
            if "id" not in part:
                continue
            key = _key(part["id"])
            if "method" in part:
                self.asked.add(key)
                self.dropped.discard(key)
            else:
                self.calls.pop(key, None)
                self.frames.pop(key, None)
                if key == self.opening_key:
                    self.greeted = True
        self.to_harness += line + b"\n"

    # -- the copying loop -----------------------------------------------------------------------

    def run(self):
        os.set_blocking(self.source, False)
        os.set_blocking(self.sink, False)
        if self.link is not None:
            self.link.setblocking(False)
        self._feed_server(b"")
        while self.harness_open:
            self._turn()
        self._finish()
        return 0

    def _wanted(self):
        """What this turn waits for: the streams to read from and those with bytes to write."""

        link = self.link
        reads: list = [self.source] if len(self.to_server) < BUFFER_BYTES else []
        writes: list = [self.sink] if self.to_harness else []
        if link is not None:
            if len(self.to_harness) < BUFFER_BYTES:
                reads.append(link)
            if self.to_server:
                writes.append(link)
        return reads, writes

    def _turn(self):
        link = self.link
        readable, writable, _ = select.select(*self._wanted(), [])
        if self.sink in writable:
            self._write_harness()
        # The server's answers are taken before anything is sent to it: a send that fails ends
        # the link, and what had arrived by then was answered.
        if link in readable:
            self._read_server(link)
        if link in writable and self.link is link:
            self._write_server(link)
        if self.source in readable:
            self._read_harness()

    def _write_harness(self):
        try:
            del self.to_harness[: os.write(self.sink, self.to_harness)]
        except BlockingIOError:
            pass
        except OSError:
            # The harness no longer reads: the thread is over, whatever its other side says.
            self.to_harness.clear()
            self.harness_open = False
            self.harness_gone = True

    def _write_server(self, link):
        try:
            taken = link.send(self.to_server)
        except BlockingIOError:
            return
        except OSError:
            self._take_rest(link)
            self.lost()
            return
        del self.to_server[:taken]
        self.passed += taken

    def _take_rest(self, link):
        """What a link that has just failed still holds from its server."""

        with contextlib.suppress(OSError):
            while True:
                data = link.recv(65536)
                if not data:
                    return
                self._feed_server(data)

    def _read_server(self, link):
        try:
            data = link.recv(65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if data:
            self._feed_server(data)
        else:
            self.lost()

    def _read_harness(self):
        try:
            data = os.read(self.source, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if data:
            self._feed_harness(data)
        else:
            self.harness_open = False

    def _feed_server(self, data):
        *lines, self.from_server = (self.from_server + data).split(b"\n")
        for line in lines:
            if line.strip():
                self.server_frame(line)

    def _feed_harness(self, data):
        *lines, self.from_harness = (self.from_harness + data).split(b"\n")
        for line in lines:
            if line.strip():
                self.harness_frame(line)

    def _finish(self):
        """The harness closed its side: hand each side what is still unsent, then leave.

        The harness gets what is buffered for it first, also the answers this process wrote
        itself when it has no server, then what the server still answers. Frames are written
        whole while the harness takes them, and no step waits longer than its time for a side
        that does not take.
        """

        deadline = time.monotonic() + DRAIN_SECONDS
        self._flush_harness(deadline)
        link, self.link = self.link, None
        if link is None:
            return
        with contextlib.suppress(OSError):
            link.settimeout(FLUSH_SECONDS)
            if self.to_server:
                link.sendall(self.to_server)
            link.shutdown(socket.SHUT_WR)
        self._drain(link, deadline)
        link.close()
        self._flush_harness(deadline)

    def _drain(self, link, deadline):
        """Copy what the server still answers until it closes its side or the time is over."""

        while not self.harness_gone:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            link.settimeout(remaining)
            try:
                data = link.recv(65536)
            except OSError:
                return
            if not data:
                return
            self._feed_server(data)
            self._flush_harness(deadline)

    def _flush_harness(self, deadline):
        """Write what is buffered for the harness, while it takes it and the time allows."""

        while self.to_harness and not self.harness_gone:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            _, writable, _ = select.select([], [self.sink], [], remaining)
            if writable:
                self._write_harness()


def main(argv):
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    # Each child of this process stays its own until it reaps it, whatever started it left.
    children.own_children()
    try:
        seat = Seat(dict(zip(argv[0::2], argv[1::2], strict=True)))
    except (KeyError, ValueError):
        sys.stderr.write("usage: forwarder.py --seat <agent id> --config <settings file>\n")
        return 2
    try:
        deadline = STARTED + DEADLINE_SECONDS
        seat.locate(deadline)
        link, rest = open_link(seat, deadline, wire.OPENED_AT_START)
    except NoServer as error:
        return fall_back(seat, str(error))
    except OSError as error:
        # Whatever failed on the way to a server, the thread is served: by this process itself.
        return fall_back(seat, f"the way to the seat's server failed: {error}")
    # The record is written only once a server has greeted, with that server's binding, so the
    # fallback above starts with none of this process's own.
    registration = binding.BindingRegistration()
    registration.refresh(seat.binding_info)
    try:
        return Session(seat, link, rest, registration).run()
    finally:
        registration.cleanup()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
