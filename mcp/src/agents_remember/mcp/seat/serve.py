"""The process a forwarder starts for a seat: it takes the seat's socket, then becomes the server.

usage: python -P serve.py --config <settings file> --seat <agent id> --socket <path>
                          --alive-fd <descriptor> [--idle-seconds <seconds>]

The socket is taken first, with the standard library only, and the product is loaded after. A
forwarder that finds the socket's path therefore finds a listener behind it: connections wait in
the listener's queue until the product is loaded and the first one is greeted.

The path is put in place by a hard link from a name of this process's own, after ``listen``. So
the path never names a socket that refuses while its server is alive, and of two servers that
start for one seat and build exactly one gets the path; the other leaves.
"""

import contextlib
import importlib.util
import os
import socket
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
# Forwarders that arrive while the product loads wait in the queue; a seat has tens of threads.
BACKLOG = 128
REQUIRED = ("--config", "--seat", "--socket", "--alive-fd")


def _load(name):
    """A module of this folder, loaded by its path, as the forwarder loads it."""

    path = os.path.join(HERE, f"{name}.py")
    spec = importlib.util.spec_from_file_location(f"_ar_seat_{name}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"{path} cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


place = _load("place")


def publish(path):
    """A listening socket whose path is ``path``; ``None`` when another server has that path."""

    temporary = place.temporary_path(path, os.getpid())
    # The name carries this process's id, so a file found under it was left by a dead process.
    with contextlib.suppress(OSError):
        os.unlink(temporary)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    # The socket file is made with the mode the mask leaves: no moment with a wider one.
    mask = os.umask(0o777 & ~place.SOCKET_MODE)
    try:
        listener.bind(temporary)
    finally:
        os.umask(mask)
    try:
        listener.listen(BACKLOG)
        os.link(temporary, path)
    except FileExistsError:
        listener.close()
        return None
    except BaseException:
        listener.close()
        raise
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
    return listener


def file_identity(path):
    status = os.lstat(path)
    return status.st_dev, status.st_ino


class Published:
    """This process's socket path and error log in the folder, and how it gives them up, once.

    Once, because the path is free for the next server of the seat from the moment it is removed:
    a second look at the same names would be a look at that server's files.
    """

    def __init__(self, path):
        self.path = path
        self.identity = file_identity(path)
        self.given_up = False
        self.own_log = None

    def _names_this_socket(self):
        try:
            return file_identity(self.path) == self.identity
        except OSError:
            return False

    def leave(self):
        """Give up the path at the server's own ending; the caller holds the folder's lock.

        The error log goes to a name of this process alone before the path goes. No server is
        started at a path that exists, so the next server of the seat finds no log under the
        shared name and gets one of its own, and what this process still writes stays readable.
        """

        if self.given_up:
            return
        self.given_up = True
        if not self._names_this_socket():
            return  # the folder was cleared under this server: no name in it is its own
        ended = place.ended_log_path(self.path, os.getpid())
        with contextlib.suppress(OSError):
            os.rename(place.log_path(self.path), ended)
            self.own_log = ended
        with contextlib.suppress(OSError):
            os.unlink(self.path)

    def fail(self):
        """Give up the path of a server that did not come to its own ending.

        Its log stays under the shared name: the forwarder that started it reads the cause there,
        and the next start in the folder keeps the log's end.
        """

        if self.given_up:
            return
        self.given_up = True
        if self._names_this_socket():
            with contextlib.suppress(OSError):
                os.unlink(self.path)

    def remove_log(self):
        """After an ending without an error: remove the log, which no other process names."""

        if self.own_log is not None:
            with contextlib.suppress(OSError):
                os.unlink(self.own_log)


def read_options(argv):
    """The arguments as a mapping; ``None`` when one is missing or not of its kind."""

    try:
        options = dict(zip(argv[0::2], argv[1::2], strict=True))
        int(options["--alive-fd"])
    except (KeyError, ValueError):
        return None
    return options if all(name in options for name in REQUIRED) else None


def main(argv):
    options = read_options(argv)
    if options is None:
        sys.stderr.write(
            "usage: serve.py --config <settings file> --seat <agent id> --socket <path> "
            "--alive-fd <descriptor> [--idle-seconds <seconds>]\n"
        )
        return 2
    path, alive = options["--socket"], int(options["--alive-fd"])
    listener = publish(path)
    if listener is None:
        return 0  # another server of this seat and build took the socket first
    published = Published(path)
    # The starter reads the end of this pipe as "its server has its socket, or is gone".
    os.close(alive)
    try:
        from agents_remember.mcp.seat_server import run_seat_server  # noqa: PLC0415

        code = run_seat_server(options, listener, published.leave)
    finally:
        published.fail()
        listener.close()
    if code == 0:
        # A server that ended as it should leaves nothing; one that failed leaves its log, whose
        # end the next start in this folder keeps in the folder's crash log.
        published.remove_log()
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
