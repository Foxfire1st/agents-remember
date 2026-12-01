"""Where a seat's socket lives and what it is called.

The folder is the product's own and short: ``/run/user/<uid>/agents-remember`` where the user's
runtime folder exists and belongs to the user, else ``/tmp/agents-remember-<uid>``. The uid is the
process's. No variable of the surrounding environment decides the path: a sandbox removes them,
and two processes of one seat must name the same socket whatever environment each was given.

The name is ``<seat>.<build>.sock``. ``<seat>`` comes from the seat's id and the settings file,
so two seats, and a sandbox's seat and an installation's seat, never share a socket. ``<build>``
comes from the build's identity, so a server of another build is another socket.

What a dead server leaves in the folder is removed by the next start there (``sweep``), the end of
its error log kept in the folder's one crash log, which is cut.

Standard library only: the forwarder loads this file by its path.
"""

import contextlib
import fcntl
import os
import stat
import time

try:  # the interpreter's built-in SHA-2; ``hashlib`` would load OpenSSL into every forwarder
    from _sha2 import sha256  # pyright: ignore[reportMissingImports]
except ImportError:  # pragma: no cover - an interpreter without the built-in module
    from hashlib import sha256

# macOS admits 103 bytes of socket path and Linux 107.
SOCKET_PATH_LIMIT = 103
FOLDER_MODE = 0o700
SOCKET_MODE = 0o600
SEAT_DIGITS = 20
BUILD_DIGITS = 12
SOCKET_SUFFIX = ".sock"
LOG_SUFFIX = ".log"
# A starting server binds under this suffix and links its socket into place once it listens.
TEMPORARY_SUFFIX = ".tmp"
LOCK_NAME = "lock"
CRASH_LOG_NAME = "crashes.log"
# What a dead server left is removed at once when its socket refuses; a file without a socket
# may belong to a server that is starting, and is removed only when it is this old.
STALE_SECONDS = 60.0
CRASH_TAIL_BYTES = 64 * 1024
CRASH_LOG_BYTES = 256 * 1024
# The longest time a sweep waits for one socket to refuse or take a connection.
PROBE_SECONDS = 1.0


class NoSocketFolder(Exception):
    """This user has no folder in which a seat's socket may live; the text says why."""


def runtime_parent(uid: int) -> str:
    return f"/run/user/{uid}"


def folder_candidates(uid: int) -> tuple[str, str]:
    """The first place and the second, in that order."""

    return (f"{runtime_parent(uid)}/agents-remember", f"/tmp/agents-remember-{uid}")


def _owned_folder(path: str, uid: int) -> bool:
    """A real folder (no link) of this user."""

    try:
        status = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(status.st_mode) and status.st_uid == uid


def socket_folder(uid: int | None = None) -> str:
    """The folder for this user's seat sockets, found or created; refuses one that is not theirs alone.

    Which of the two places is used depends only on whether the user's runtime folder exists and
    belongs to the user at this moment. A new server is started only there. A thread looks for its
    seat's server in the other place as well (``other_folder``), so a seat whose server started in
    the second place before the runtime folder appeared keeps that one server. Where the runtime
    folder goes while a seat is served, its socket goes with it: a thread that starts after that
    finds none and starts a server in the second place, and until the first one has ended by its
    idle rule the seat has two servers.
    """

    owner = os.getuid() if uid is None else uid
    first, second = folder_candidates(owner)
    chosen = first if _owned_folder(runtime_parent(owner), owner) else second
    try:
        os.mkdir(chosen, FOLDER_MODE)
    except FileExistsError:
        pass
    except OSError as error:
        raise NoSocketFolder(f"the socket folder {chosen} cannot be created: {error}") from error
    try:
        status = os.lstat(chosen)
    except OSError as error:
        raise NoSocketFolder(f"the socket folder {chosen} cannot be read: {error}") from error
    if not stat.S_ISDIR(status.st_mode):
        raise NoSocketFolder(f"the socket folder {chosen} is not a folder")
    if status.st_uid != owner:
        raise NoSocketFolder(f"the socket folder {chosen} belongs to another user")
    if stat.S_IMODE(status.st_mode) & 0o077:
        raise NoSocketFolder(f"the socket folder {chosen} is open to other users")
    return chosen


def other_folder(chosen: str, uid: int | None = None) -> str | None:
    """The place that is not ``chosen``, when it holds a folder of this user alone; else ``None``.

    It is only looked in, for a server of the seat that started there: it is never created.
    """

    owner = os.getuid() if uid is None else uid
    for folder in folder_candidates(owner):
        if folder != chosen and _private_folder(folder, owner):
            return folder
    return None


def _private_folder(path: str, uid: int) -> bool:
    """A real folder of this user that no other user may enter."""

    try:
        status = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISDIR(status.st_mode)
        and status.st_uid == uid
        and not stat.S_IMODE(status.st_mode) & 0o077
    )


def seat_key(seat: str, settings_file: str) -> str:
    """The seat's part of the name: its id and the settings file it is served with."""

    digest = sha256()
    digest.update(seat.encode("utf-8", "surrogateescape"))
    digest.update(b"\0")
    digest.update(os.path.abspath(settings_file).encode("utf-8", "surrogateescape"))
    return digest.hexdigest()[:SEAT_DIGITS]


def build_key(source_digest: str) -> str:
    """The build's part of the name: the first digits of its source digest."""

    return source_digest.rpartition(":")[2][:BUILD_DIGITS]


def socket_path(folder: str, seat: str, settings_file: str, source_digest: str) -> str:
    """The one socket path of this seat and build."""

    path = f"{folder}/{seat_key(seat, settings_file)}.{build_key(source_digest)}{SOCKET_SUFFIX}"
    if len(os.fsencode(path)) > SOCKET_PATH_LIMIT:  # pragma: no cover - both folders are short
        raise NoSocketFolder(f"the socket path is longer than {SOCKET_PATH_LIMIT} bytes: {path}")
    return path


def log_path(socket: str) -> str:
    """The error log of the server that owns ``socket``."""

    return socket[: -len(SOCKET_SUFFIX)] + LOG_SUFFIX


def temporary_path(socket: str, pid: int) -> str:
    """Where the server ``pid`` binds before its socket is put in place."""

    return f"{socket[: -len(SOCKET_SUFFIX)]}.{pid}{TEMPORARY_SUFFIX}"


def ended_log_path(socket: str, pid: int) -> str:
    """Where the error log of the server ``pid`` lies once that server has given up ``socket``."""

    return f"{socket[: -len(SOCKET_SUFFIX)]}.{pid}{LOG_SUFFIX}"


def open_lock(folder: str) -> int:
    """The folder's lock file, opened and not yet held. Closing the descriptor frees the lock.

    The lock is held by the one process that changes which sockets the folder names: a forwarder
    while it removes what dead servers left and starts a server, and a server while it ends.
    """

    return os.open(os.path.join(folder, LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)


def try_lock(descriptor: int) -> bool:
    """Take the lock if it is free at this moment; the caller decides how long it tries."""

    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _remove(path: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(path)


def _age(path: str) -> float:
    try:
        return time.time() - os.lstat(path).st_mtime
    except OSError:
        return 0.0


def keep_tail(folder: str, log: str) -> None:
    """Put the end of a dead server's error log into the folder's one crash log, which is cut."""

    try:
        with open(log, "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            if not size:
                return
            stream.seek(max(0, size - CRASH_TAIL_BYTES))
            tail = stream.read()
    except OSError:
        return
    crash = os.path.join(folder, CRASH_LOG_NAME)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    head = f"\n=== {stamp} {os.path.basename(log)} ===\n".encode()
    try:
        descriptor = os.open(crash, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return
    # The crash log is a help for a reader; a start does not fail over it.
    with contextlib.suppress(OSError), os.fdopen(descriptor, "r+b") as stream:
        kept = (stream.read() + head + tail)[-CRASH_LOG_BYTES:]
        stream.seek(0)
        stream.truncate()
        stream.write(kept)


def sweep(folder: str, deadline: float, refuses) -> None:
    """Remove what dead servers left in the folder. The caller holds the folder's lock.

    A socket that refuses a connection has no live server: a live one's socket accepts from the
    moment its path exists. Its error log goes with it, the end of it into the crash log first.
    ``refuses(path, seconds)`` tells whether the socket at ``path`` refuses, waiting at most
    ``seconds``. The sweep ends at ``deadline`` with what it has done; the next start goes on.
    """

    try:
        names = set(os.listdir(folder))
    except OSError:
        return
    for name in sorted(names):
        probe_seconds = min(PROBE_SECONDS, deadline - time.monotonic())
        if probe_seconds <= 0:
            return
        path = os.path.join(folder, name)
        if name.endswith(SOCKET_SUFFIX):
            _sweep_socket(folder, path, refuses, probe_seconds)
        elif name.endswith(TEMPORARY_SUFFIX):
            _sweep_temporary(path, refuses, probe_seconds)
        elif name.endswith(LOG_SUFFIX) and name != CRASH_LOG_NAME:
            _sweep_log(folder, path, names)


def _sweep_socket(folder: str, path: str, refuses, probe_seconds: float) -> None:
    if refuses(path, probe_seconds):
        log = log_path(path)
        keep_tail(folder, log)
        _remove(log)
        _remove(path)


def _sweep_temporary(path: str, refuses, probe_seconds: float) -> None:
    # A server that is starting binds here and refuses until it listens: only an old one is dead.
    if _age(path) > STALE_SECONDS and refuses(path, probe_seconds):
        _remove(path)


def _sweep_log(folder: str, path: str, names: set[str]) -> None:
    # A log without a socket may belong to a server that is starting or one that is ending: only
    # an old one is left over.
    name = os.path.basename(path)
    socket_name = name[: -len(LOG_SUFFIX)] + SOCKET_SUFFIX
    if socket_name not in names and _age(path) > STALE_SECONDS:
        keep_tail(folder, path)
        _remove(path)
