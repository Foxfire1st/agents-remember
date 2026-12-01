"""What serving a seat leaves on disk stays bounded, whatever came before.

The socket folder holds what live and starting servers use; a starting forwarder's sweep removes
what dead servers left there and keeps the end of their error logs in one crash log that is cut.
The coordination root's file of threads that were not served the ordinary way keeps its newest
lines. Each bound is shown at two sizes of input at least.
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.mcp import seat_serving_record
from agents_remember.mcp.seat import place
from agents_remember.mcp.serving_way import FALLBACK
from test_seat_forwarder_parts import DIGEST, SEAT_FOLDER, _by_path

SETTINGS = "/install/agents-remember-settings.json"
# Never in a tail or a crash log's head: what of it is left is what the cut kept of the older log.
OLDER = b"\0"
# More than one crash log head takes: its time stamp and the name of a log of this folder.
HEAD_ROOM = 128


def _forwarder() -> ModuleType:
    return _by_path(SEAT_FOLDER / "forwarder.py", "_ar_seat_forwarder_under_test")


def _sweep(forwarder: ModuleType, folder: str) -> None:
    """The sweep a forwarder's start runs, with its probe and time enough to finish."""

    forwarder.place.sweep(folder, time.monotonic() + 600.0, forwarder.refuses)


def _short_folder() -> tempfile.TemporaryDirectory[str]:
    """A folder whose socket paths fit, whatever the test's own folder is."""

    return tempfile.TemporaryDirectory(prefix="ars-", dir="/tmp")


def _dead_socket(path: str) -> None:
    """The socket file a killed server leaves: bound once, and nothing listens behind it."""

    left = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    left.bind(path)
    left.close()


def _written(path: str, body: bytes, age: float = 0.0) -> str:
    Path(path).write_bytes(body)
    return _aged(path, age)


def _aged(path: str, age: float) -> str:
    then = time.time() - age
    os.utime(path, (then, then))
    return path


def _lay_out(
    folder: str, young: float, old: float
) -> tuple[list[socket.socket], set[str], dict[str, bytes]]:
    """A dead server, a live one, one coming up, and what two others left by their own names.

    Returns the sockets the caller holds open, the names a sweep keeps, and the logs it takes
    with what each of them holds.
    """

    dead, live, starting = (
        place.socket_path(folder, seat, SETTINGS, DIGEST)
        for seat in ("seat-dead", "seat-live", "seat-starting")
    )
    _dead_socket(dead)
    _written(place.log_path(dead), b"dead: its last words\n")
    listening = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listening.bind(live)
    listening.listen()
    # An idle server writes nothing for long: its log stays with its socket, whatever its age.
    _written(place.log_path(live), b"live: serving\n", old)
    # A server that is coming up has bound under its own name and does not listen yet.
    coming_up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    coming_up.bind(place.temporary_path(starting, 41))
    _aged(place.temporary_path(starting, 41), young)
    _written(place.log_path(starting), b"starting: loading\n", young)
    # What dead servers left by names of their own: a bind and the log of an ending.
    _dead_socket(place.temporary_path(starting, 42))
    _aged(place.temporary_path(starting, 42), old)
    _written(place.ended_log_path(live, 43), b"ending: still writing\n", young)
    _written(place.ended_log_path(live, 44), b"ended: its last words\n", old)
    kept = {
        live,
        place.log_path(live),
        place.temporary_path(starting, 41),
        place.log_path(starting),
        place.ended_log_path(live, 43),
    }
    gone = {
        place.log_path(dead): b"dead: its last words\n",
        place.ended_log_path(live, 44): b"ended: its last words\n",
    }
    return [listening, coming_up], {os.path.basename(name) for name in kept}, gone


def test_a_sweep_removes_what_dead_servers_left_and_keeps_what_live_and_starting_ones_use() -> None:
    forwarder = _forwarder()
    with _short_folder() as folder:
        lock = place.open_lock(folder)
        assert place.try_lock(lock), "a sweep runs under the folder's lock"
        held, kept, gone = _lay_out(folder, place.STALE_SECONDS - 5, place.STALE_SECONDS + 5)
        try:
            _sweep(forwarder, folder)
        finally:
            for each in held:
                each.close()
            os.close(lock)

        assert set(os.listdir(folder)) == kept | {place.LOCK_NAME, place.CRASH_LOG_NAME}
        crash = (Path(folder) / place.CRASH_LOG_NAME).read_bytes()
        for log, body in gone.items():
            assert crash.count(f" {os.path.basename(log)} ===\n".encode() + body) == 1
        assert crash.count(b"===\n") == len(gone), "only the logs that went are in the crash log"


def _dead_servers(folder: str, count: int, size: int) -> list[bytes]:
    """``count`` dead servers' sockets with an error log of ``size`` bytes each, in sweep order."""

    logs: dict[str, bytes] = {}
    for number in range(count):
        path = place.socket_path(folder, f"seat-{number}", SETTINGS, DIGEST)
        _dead_socket(path)
        body = (f"{number:05d}|".encode() * size)[:size]
        _written(place.log_path(path), body)
        logs[os.path.basename(path)] = body
    return [logs[name] for name in sorted(logs)]


def test_the_crash_log_keeps_the_newest_ends_within_its_bound_at_every_size(
    subtests: pytest.Subtests,
) -> None:
    forwarder = _forwarder()
    bound = place.CRASH_LOG_BYTES
    # Few short logs on a crash log with room, and many logs that are more than it holds on a
    # crash log already at its bound.
    for count, size, older in ((3, 100, 1000), (40, 16 * 1024, bound)):
        with subtests.test(count=count, size=size), _short_folder() as folder:
            crash = Path(folder) / place.CRASH_LOG_NAME
            crash.write_bytes(OLDER * older)
            tails = _dead_servers(folder, count, size)

            _sweep(forwarder, folder)

            kept = crash.read_bytes()
            assert os.listdir(folder) == [place.CRASH_LOG_NAME], "the folder keeps no dead server"
            assert len(kept) <= bound
            assert kept.endswith(tails[-1])
            # As many of the newest ends as fit are whole; a head line is below HEAD_ROOM.
            whole = min(count, bound // (size + HEAD_ROOM))
            assert all(tail in kept for tail in tails[-whole:]), "the newest ends are whole"
            if count * (size + HEAD_ROOM) + older <= bound:
                assert kept.startswith(OLDER * older), "below its bound nothing is cut"
            else:
                # The oldest go first: the older log and the first dead server's end.
                assert (len(kept), OLDER in kept, tails[0] in kept) == (bound, False, False)

    # One long log of a server that failed to start: only its end reaches the crash log, so the
    # crash log is the same size whatever the log's.
    for times in (2, 16):
        with subtests.test(log_bytes=times * place.CRASH_TAIL_BYTES), _short_folder() as folder:
            seat = SimpleNamespace(
                folder=folder, path=place.socket_path(folder, "seat-a", SETTINGS, DIGEST)
            )
            log = Path(place.log_path(seat.path))
            body = bytes(range(256)) * (times * place.CRASH_TAIL_BYTES // 256)
            log.write_bytes(body)

            forwarder.fold_log(seat)

            kept = (Path(folder) / place.CRASH_LOG_NAME).read_bytes()
            head, tail = kept[: -place.CRASH_TAIL_BYTES], kept[-place.CRASH_TAIL_BYTES :]
            assert tail == body[-place.CRASH_TAIL_BYTES :]
            assert head.startswith(b"\n=== ") and head.endswith(f" {log.name} ===\n".encode())
            assert head.count(b"\n") == 2, "one head line and the end of the log, nothing more"
            # Emptied, not removed: a server still coming up behind it writes on into it.
            assert log.stat().st_size == 0


def test_the_seat_serving_file_keeps_its_newest_lines_at_every_size(
    subtests: pytest.Subtests, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        seat_serving_record, "process_serving_build", lambda: SimpleNamespace(source_digest=DIGEST)
    )
    bound, written = seat_serving_record.KEPT_LINES, 3
    # An empty file; one a line short of its bound, which the writes carry over it; and one far
    # longer, which the next write cuts back to the bound at once. Each write is a rewrite of the
    # whole file, so the earlier lines are laid down in one write rather than one call each.
    for earlier in (0, bound - 1, 2 * bound):
        with subtests.test(earlier=earlier):
            root = tmp_path / str(earlier)
            config = McpRuntimeConfig(root / "settings.json", root, root, root)
            path = seat_serving_record.seat_serving_file(config)
            path.parent.mkdir(parents=True)
            path.write_text(
                "".join(json.dumps({"seat": f"seat-{number}"}) + "\n" for number in range(earlier)),
                encoding="utf-8",
            )
            total = earlier + written
            for number in range(earlier, total):
                seat_serving_record.record_seat_serving(
                    config, seat=f"seat-{number}", way=FALLBACK, reason=f"cause {number}"
                )

            lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            newest = range(max(0, total - bound), total)
            assert [line["seat"] for line in lines] == [f"seat-{number}" for number in newest]
            assert {(line["way"], line["build"]) for line in lines[-written:]} == {
                (FALLBACK, DIGEST)
            }
