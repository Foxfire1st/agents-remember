#!/usr/bin/env python3
"""MIK-R204 rule 7: measure one AR server start, from process spawn to the completed tool list.

This measures the thing the requirement names -- **spawn through the completed `tools/list` answer,
including `initialize` and including the server's own tool-call-free refusal path** -- and records what
makes the number comparable: the two answers' arrival times, the host's load before and after, the
interpreter and dependency versions, the source identity, the cache conditions and the exact command.

It is a bounded wall-clock witness, not an any-load promise: the bound is 5.0 s on this 20-logical-CPU
host at one-minute load at most 40, and a run outside that load is reported as unrepresentative rather
than quietly kept.

Usage (from the worktree root, with the venv python):

    .venv/bin/python scripts/measure-ar-server-start.py --mode ordinary
    .venv/bin/python scripts/measure-ar-server-start.py --mode explainer
    .venv/bin/python scripts/measure-ar-server-start.py --mode ordinary --repeat 3 --out /var/tmp/x.json
    .venv/bin/python scripts/measure-ar-server-start.py --route plain

The server is started exactly as a seat's harness starts it: the command and the environment are
the tool-server definition that the product's launch builds (`cli/paseo_launch.py`), which is the
seat's forwarder. Each run is a seat of its own with two threads. The first thread's forwarder
starts the seat's server; the second one, started while the first is still open, joins that server.
Both times are taken, and the bound is judged on the first thread. `--route plain` measures the
full server on its own standard streams with the same environment, once per thread, for comparison.

After both tool lists, outside the times, each thread is asked `server_info`: a sample counts for
its route only when the route is observed. On the forwarder route both threads must still run the
forwarder, both must be served by the seat's server with one and the same process id, and that
process must be the seat's only server; a fallback, a second server or a thread without an answer
is a route mismatch. On the plain route each thread must be served by its own process. A run with a
mismatch is named in `route_errors` and fails the script, whatever its times.

A seat's server ends by itself when it has been idle. The script waits for the servers it started
before it returns, and its record says whether all of them ended.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

#: The requirement's bound, in seconds, and the load it is stated at.
BOUND_SECONDS = 5.0
STATED_LOAD = 40.0

REPO = "agents-remember"
TASK = "260928_measure-server-start"
LEAF = "260928-MIK-L999"

ROUTES = ("forwarder", "plain")
#: The last parts of the path of a seat server's entry file, and of the forwarder's file.
SEAT_SERVER_ENTRY = ("mcp", "seat", "serve.py")
FORWARDER_FILE = ("mcp", "seat", "forwarder.py")
#: The ways ``server_info`` names: the seat's one server, and a full server of the thread's own.
SEAT_SERVER = "seat server"
OWN_SERVER = "own server"
#: How long the servers of the measured seats get to end by themselves after their last thread.
SERVERS_END_SECONDS = 90.0
THREAD_END_SECONDS = 10.0
#: The last lines of a thread's standard error that are kept, for the cause when it fails.
ERROR_LINES = 40
#: Those lines of every thread started, by its process id.
_ERRORS: dict[int, collections.deque[str]] = {}


@dataclass(frozen=True)
class SeatBinding:
    """What the product's launch reads from a binding: the seat's id and its variables."""

    agent_id: str
    variables: dict[str, str]

    def environment(self) -> dict[str, str]:
        return dict(self.variables)


def load_average() -> float:
    """This host's one-minute load, as the requirement states it."""

    try:
        return os.getloadavg()[0]
    except (OSError, AttributeError):  # pragma: no cover - not reachable on this host
        return float("nan")


def write_world(root: Path) -> Path:
    """A minimal coordination world and its settings file."""

    (root / "tasks" / REPO / TASK).mkdir(parents=True, exist_ok=True)
    (root / "repo").mkdir(exist_ok=True)
    (root / "memory").mkdir(exist_ok=True)
    (root / "explainer" / REPO / TASK / LEAF).mkdir(parents=True, exist_ok=True)
    # Settings must not live inside the coordinator root (runtime_config refuses it), so they sit beside it.
    settings = root.parent / (root.name + "-settings.json")
    settings.write_text(
        json.dumps(
            {
                "coordinationRoot": str(root),
                "workspaceRoot": str(root / "workspace"),
                "transcriptRoot": str(root / "transcripts"),
                "repositories": {
                    REPO: {"path": str(root / "repo"), "memoryRoot": str(root / "memory")}
                },
            },
            indent=1,
        ),
        encoding="utf-8",
    )
    return settings


def seat_binding(root: Path, *, explainer: bool) -> SeatBinding:
    """A new seat of the measured kind: a Worker of the world's leaf, or its explainer."""

    seat = str(uuid.uuid4())
    if explainer:
        binding = {
            "capability": "explainer",
            "agent": seat,
            "request": "measure-1",
            "repository": REPO,
            "task": TASK,
            "leaf": LEAF,
            "workspace": str(root / "explainer" / REPO / TASK / LEAF),
            "generation": 1,
            "seat": seat,
        }
        return SeatBinding(seat, {"AR_EXPLAINER_BINDING": json.dumps(binding)})
    # The measurer imports the product; the measured processes are started after it.
    from agents_remember.application.agent_binding import AgentBinding  # noqa: PLC0415
    from agents_remember.models.task_document_ref import TaskDocumentRef  # noqa: PLC0415

    worker = AgentBinding(
        agent_id=seat,
        role="worker",
        request_id=str(uuid.uuid4()),
        report_path=str(root / "reports" / "measure.md"),
        master_ref=TaskDocumentRef(repository=REPO, path=f"{TASK}/task.json"),
        task_ref=TaskDocumentRef(repository=REPO, path=f"{TASK}/01_measure.json"),
    )
    return SeatBinding(seat, worker.environment())


def seat_launch(
    settings: Path, binding: SeatBinding, route: str
) -> tuple[list[str], dict[str, str]]:
    """The command and the environment with which a harness starts the seat's tool server."""

    from agents_remember.cli.paseo_launch import tool_server_definition  # noqa: PLC0415

    definition = tool_server_definition(settings, binding)  # type: ignore[arg-type]
    inherited = {
        key: value
        for key, value in os.environ.items()
        if key not in ("AR_EXPLAINER_BINDING", "AR_EXPLAINER_WORKSPACE")
    }
    command = [definition["command"], *definition["args"]]
    if route == "plain":
        command = [sys.executable, "-P", "-m", "agents_remember.mcp", "--config", str(settings)]
    return command, {**inherited, **definition["env"]}


def resident_kib(pid: int) -> int | None:
    """The resident memory of a process in KiB; ``None`` when it cannot be read."""

    try:
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in status.splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1])
    return None


def seat_server_pids(seat: str) -> list[int]:
    """The running tool servers of one seat, known by their command line."""

    found: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        argv = [part.decode("utf-8", "replace") for part in raw.rstrip(b"\0").split(b"\0")]
        runs_server = any(Path(part).parts[-3:] == SEAT_SERVER_ENTRY for part in argv)
        if runs_server and seat in argv:
            found.append(int(entry.name))
    return found


def _drain(process: subprocess.Popen[str], kept: collections.deque[str]) -> None:
    """Read a thread's standard error until it closes, keeping its last lines."""

    if process.stderr is None:
        return
    with contextlib.suppress(OSError, ValueError):
        for line in process.stderr:
            kept.append(line)


def _exchange(process: subprocess.Popen[str], payload: dict[str, Any]) -> dict[str, Any]:
    """Send one request to a thread and return its answer; a notice before it is passed over."""

    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(json.dumps(payload) + "\n")
    process.stdin.flush()
    while True:
        line = process.stdout.readline()
        if not line:
            stderr = "".join(_ERRORS.get(process.pid, ()))
            raise RuntimeError(f"the server closed the pipe: {stderr[-2000:]}")
        answer = json.loads(line)
        if answer.get("id") == payload["id"]:
            return answer


def start_thread(
    command: list[str], env: dict[str, str]
) -> tuple[subprocess.Popen[str], dict[str, Any]]:
    """Start one thread's tool server, take initialize and tools/list, and time each answer."""

    observed_at_start = load_average()
    spawn = time.monotonic()
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
        bufsize=1,
    )
    # Standard error is read while the thread runs: a server that writes more than a pipe holds
    # would otherwise stop until it is read, and answer nothing.
    kept = _ERRORS[process.pid] = collections.deque(maxlen=ERROR_LINES)
    threading.Thread(target=_drain, args=(process, kept), daemon=True).start()
    try:
        initialized = _exchange(
            process,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "measure-ar-server-start", "version": "1"},
                },
            },
        )
        initialize_at = time.monotonic() - spawn
        assert process.stdin is not None
        process.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        )
        process.stdin.flush()
        listed = _exchange(
            process, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        )
        tools_at = time.monotonic() - spawn
    except BaseException:
        process.kill()
        process.wait(timeout=THREAD_END_SECONDS)
        raise

    tools = (listed.get("result") or {}).get("tools") or []
    return process, {
        "initialize_seconds": round(initialize_at, 3),
        "tool_list_seconds": round(tools_at, 3),
        "tool_count": len(tools),
        "first_tools": [tool.get("name") for tool in tools[:5]],
        "initialize_ok": "result" in initialized,
        "load_before": round(observed_at_start, 2),
        "load_after": round(load_average(), 2),
        "thread_process_resident_kib": resident_kib(process.pid),
    }


def _runs_forwarder(pid: int) -> bool:
    """Whether the process ``pid`` still runs the forwarder (a fallback has become a server)."""

    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    argv = [part.decode("utf-8", "replace") for part in raw.rstrip(b"\0").split(b"\0")]
    return any(Path(part).parts[-3:] == FORWARDER_FILE for part in argv)


def thread_route(process: subprocess.Popen[str]) -> dict[str, Any]:
    """How a thread is served, from its own ``server_info``, asked after its times were taken."""

    route: dict[str, Any] = {"thread_pid": process.pid}
    try:
        answer = _exchange(
            process,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "server_info", "arguments": {}},
            },
        )
        serving = json.loads(answer["result"]["content"][0]["text"])["serving"]
    except (RuntimeError, ValueError, KeyError, IndexError, TypeError) as error:
        return {**route, "way": None, "serving_pid": None, "unanswered": str(error)[:300]}
    return {
        **route,
        "way": serving.get("way"),
        "serving_pid": serving.get("pid"),
        "reason": serving.get("reason"),
        "runs_forwarder": _runs_forwarder(process.pid),
    }


def route_errors(route: str, threads: list[dict[str, Any]], servers: list[int]) -> list[str]:
    """What keeps a run from counting for ``route``; empty when the route was observed."""

    errors = [
        f"thread {number} gave no server_info: {thread['unanswered']}"
        for number, thread in enumerate(threads, 1)
        if thread.get("unanswered")
    ]
    if errors:
        return errors
    if route == "plain":
        return _own_route_errors(threads)
    return _shared_route_errors(threads, servers)


def _own_route_errors(threads: list[dict[str, Any]]) -> list[str]:
    """Each thread must be served by a server of its own, in its own process."""

    return [
        f"thread {number} is served by {thread['way']!r} in process {thread['serving_pid']}, "
        f"not by its own process {thread['thread_pid']}"
        for number, thread in enumerate(threads, 1)
        if thread["way"] != OWN_SERVER or thread["serving_pid"] != thread["thread_pid"]
    ]


def _shared_route_errors(threads: list[dict[str, Any]], servers: list[int]) -> list[str]:
    """Each thread must still forward, to the seat's one server, which serves them all."""

    errors: list[str] = []
    for number, thread in enumerate(threads, 1):
        if thread["way"] != SEAT_SERVER:
            reason = f" ({thread['reason']})" if thread.get("reason") else ""
            errors.append(f"thread {number} is served by {thread['way']!r}{reason}")
        if not thread["runs_forwarder"]:
            errors.append(f"thread {number}'s process {thread['thread_pid']} no longer forwards")
    shared = {thread["serving_pid"] for thread in threads}
    if len(shared) != 1:
        errors.append(f"the threads are served by different processes {sorted(shared, key=str)}")
    if len(servers) != 1 or shared != set(servers):
        errors.append(
            f"the seat's servers are {servers}, its threads were served by {sorted(shared, key=str)}"
        )
    return errors


def end_thread(process: subprocess.Popen[str]) -> None:
    """End a thread as a harness does: close its input, and kill it only when it stays."""

    with contextlib.suppress(OSError):
        if process.stdin is not None:
            process.stdin.close()
    try:
        process.wait(timeout=THREAD_END_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=THREAD_END_SECONDS)
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            stream.close()
    _ERRORS.pop(process.pid, None)


def measure(settings: Path, binding: SeatBinding, route: str) -> dict[str, Any]:
    """One seat with two threads: the first thread's start, then a second thread's beside it."""

    command, env = seat_launch(settings, binding, route)
    threads: list[subprocess.Popen[str]] = []
    try:
        first, first_times = start_thread(command, env)
        threads.append(first)
        second, second_times = start_thread(command, env)
        threads.append(second)
        routes = [thread_route(thread) for thread in threads]
        servers = seat_server_pids(binding.agent_id) if route == "forwarder" else []
        server_resident = [resident_kib(pid) for pid in servers]
    finally:
        for thread in threads:
            end_thread(thread)
    return {
        **first_times,
        "second_thread": second_times,
        "seat": binding.agent_id,
        "threads_served": routes,
        "seat_server_pids": servers,
        "seat_server_resident_kib": server_resident,
        "route_errors": route_errors(route, routes, servers),
        "command": " ".join(command[1:]),
    }


def servers_ended(pids: list[int], seconds: float = SERVERS_END_SECONDS) -> bool | None:
    """Wait until the seat servers of the measured seats have ended by themselves.

    ``None`` when no server was observed: there is nothing whose end could be shown.
    """

    if not pids:
        return None

    deadline = time.monotonic() + seconds
    while any(Path(f"/proc/{pid}").exists() for pid in pids):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)
    return True


def environment_facts() -> dict[str, Any]:
    """What makes the number comparable: interpreter, dependencies, source, caches."""

    def version(name: str) -> str:
        try:
            return metadata.version(name)
        except metadata.PackageNotFoundError:
            return "absent"

    source = Path(__file__).resolve().parents[1]
    head = subprocess.run(
        ["git", "-C", str(source), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "logical_cpus": os.cpu_count(),
        "mcp": version("mcp"),
        "pydantic": version("pydantic"),
        "fastapi": version("fastapi"),
        "tiktoken": version("tiktoken"),
        "source_root": str(source),
        "source_head": head or "unknown",
        "source_dirty_files": len(
            [
                line
                for line in subprocess.run(
                    ["git", "-C", str(source), "status", "--porcelain"],
                    capture_output=True,
                    text=True,
                    check=False,
                ).stdout.splitlines()
                if line.strip()
            ]
        ),
        "bytecode_cache": "PYTHONDONTWRITEBYTECODE" in os.environ or "existing __pycache__",
    }


def run_record(
    arguments: argparse.Namespace, runs: list[dict[str, Any]], root: Path
) -> dict[str, Any]:
    """The measurement's record: its runs, the best times, and whether they count."""

    best = min(run["tool_list_seconds"] for run in runs)
    started = [pid for run in runs for pid in run["seat_server_pids"]]
    return {
        "requirement": "MIK-R204 @ v1 rule 7",
        "mode": arguments.mode,
        "route": arguments.route,
        "bound_seconds": BOUND_SECONDS,
        "stated_load": STATED_LOAD,
        "load_representative": all(run["load_before"] <= STATED_LOAD for run in runs),
        "runs": runs,
        "best_tool_list_seconds": best,
        "best_second_thread_tool_list_seconds": min(
            run["second_thread"]["tool_list_seconds"] for run in runs
        ),
        "within_bound": best <= BOUND_SECONDS,
        "route_observed": all(not run["route_errors"] for run in runs),
        "seat_servers_ended": servers_ended(started),
        "environment": environment_facts(),
        "world": str(root),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("ordinary", "explainer"), default="ordinary")
    parser.add_argument("--route", choices=ROUTES, default="forwarder")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--out", type=Path, default=None)
    arguments = parser.parse_args(argv)

    root = Path(tempfile.mkdtemp(prefix=f"ar-start-{arguments.mode}-"))
    settings = write_world(root)
    explainer = arguments.mode == "explainer"
    runs = [
        measure(settings, seat_binding(root, explainer=explainer), arguments.route)
        for _ in range(max(1, arguments.repeat))
    ]
    record = run_record(arguments, runs, root)
    print(json.dumps(record, indent=1))
    if arguments.out is not None:
        arguments.out.write_text(json.dumps(record, indent=1), encoding="utf-8")
    return 0 if record["within_bound"] and record["route_observed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
