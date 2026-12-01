"""One disposable world that runs the build's own pinned Paseo host with the packaged plugin.

The live-host evidence lane needs what the host-free tests cannot give: the plugin loaded by the
real host at the build's pin, seats that run real turns, and the host's own answers. Everything
the world installs, starts or writes lies under its root. That covers the product Node, the
`npm ci` of the packaged lock, the host home and prefix, the XDG and npm folders, and the actor's
home with its harness sessions. The port is a free one and never a live or sandbox default.

The host is provisioned and stopped through the product's own `paseo provision` and
`paseo stop` commands, run with the world's environment, as the evaluation batches do. The test
process reaches the host through the product's bridge with the same environment.

The world's environment is built from a short list of names the tools need (`PATH`, locale,
terminal, user and network proxy settings) plus the world's own folders, so no variable of the
process that runs the lane reaches the host or its actor: not the runner's harness session, its
socket or token, nor another Claude or Anthropic configuration or key.

`stop_world` always looks for processes that still name the world after the stop, whether or not
the stop succeeded. It ends each one it finds by its checked process id and fails, naming them.
The Claude credential copy is removed whether or not the stop succeeds.

A copied login may refresh and rotate its token, which would sign out the sessions that share it.
So the Claude credential file is copied in just before the host starts, and only when it has at
least an hour left. Its value is never read beyond `expiresAt`, never printed and never hashed.
The receipt keeps path, presence, size, mode and time only.
"""

from __future__ import annotations

import json
import os
import pwd
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from agents_remember.kernel.primitives.paseo_runtime_settings import (
    parse_paseo_runtime_settings,
)
from agents_remember.kernel.primitives.runtime_config import (
    McpRuntimeConfig,
    configured_paseo_runtime,
    load_config,
)
from agents_remember.serving.paseo.paseo_command import PaseoCli
from agents_remember.serving.paseo.paseo_plugin_files import publish_role_agent

# The lane runs only when its own command line names this registered pytest option. No variable
# a shell exports can opt a run in, so no inherited setting makes a run contact a service.
OPT_IN = "--live-paseo-host"
ACTOR_PROVIDER = "claude"
ACTOR_MODEL = "claude-haiku-5-5"
# Ports that other hosts and dashboards on a developer machine listen on by default.
_RESERVED_PORTS = frozenset({6767, 6820, 9785, 9786, 9797})
_CREDENTIAL_MINIMUM_SECONDS = 3600
_PROVISION_SECONDS = 1500
_STOP_SECONDS = 180
_STUB = Path(__file__).with_name("live_host_role_stub.py")
_CHECKOUT = Path(__file__).resolve().parents[2]
_CLI = (
    "from agents_remember.kernel.primitives.checkout_coordination import declare_test_process;"
    "declare_test_process();"
    "from agents_remember.cli.__main__ import main;"
    "raise SystemExit(main())"
)
# The only variables of the running process the world keeps. Anything else could select another
# runtime, home, harness session, login or key for the world's host and its actor, and a host
# removes only the few names its own release knows (Paseo 0.16.2 removes four Claude names).
_KEPT_NAMES = frozenset(
    {
        "PATH",
        "LANG",
        "LANGUAGE",
        "TERM",
        "TZ",
        "USER",
        "LOGNAME",
        "SHELL",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NODE_EXTRA_CA_CERTS",
    }
)
_KEPT_PREFIXES = ("LC_",)
_SURVIVOR_GRACE_SECONDS = 10


class LiveWorldError(AssertionError):
    """The world could not be built, run or left clean; the message names the step."""


@dataclass(frozen=True)
class LiveWorld:
    root: Path
    port: int
    environment: dict[str, str]

    @property
    def home(self) -> Path:
        return self.root / "paseo-home"

    @property
    def prefix(self) -> Path:
        return self.root / "paseo-prefix"

    @property
    def user_home(self) -> Path:
        return self.root / "actor-home"

    @property
    def project(self) -> Path:
        return self.root / "project"

    @property
    def settings_path(self) -> Path:
        return self.root / "settings" / "host-settings.json"

    @property
    def credential(self) -> Path:
        return self.user_home / ".claude" / ".credentials.json"

    @property
    def receipts(self) -> Path:
        return self.root / "receipts"

    @property
    def turn_ends(self) -> Path:
        return self.home / "agents-remember" / "turn-ends.jsonl"

    def config(self) -> McpRuntimeConfig:
        return load_config(self.settings_path)

    def cli(self) -> PaseoCli:
        settings = configured_paseo_runtime(self.config())
        if settings is None:
            raise LiveWorldError(f"{self.settings_path} holds no paseoRuntime block")
        return PaseoCli(settings)


def require_live_opt_in(config: Any) -> None:
    """Skip, before anything is built, unless this run's command line opts in to the live lane."""
    if not config.getoption(OPT_IN):
        pytest.skip(f"live-host evidence lane; run it with {OPT_IN} to use the pinned host")


def free_port() -> int:
    while True:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = int(listener.getsockname()[1])
        if port not in _RESERVED_PORTS:
            return port


def open_world(root: Path) -> LiveWorld:
    """Lay out the world's folders and settings; nothing is installed or started yet."""
    port = free_port()
    environment = _world_environment(root)
    world = LiveWorld(root, port, environment)
    for folder in (world.home, world.prefix, world.user_home, world.project, world.receipts):
        folder.mkdir(parents=True, exist_ok=True)
    for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "TMPDIR"):
        Path(environment[name]).mkdir(parents=True, exist_ok=True)
    for name in ("NPM_CONFIG_USERCONFIG", "NPM_CONFIG_GLOBALCONFIG"):
        Path(environment[name]).touch()
    runtime = {
        "installPrefix": str(world.prefix),
        "home": str(world.home),
        "listen": f"127.0.0.1:{port}",
        "providers": {},
        "embed": [],
    }
    # The product's own parser is the judge of the block, so the world cannot hold a host
    # setting the build would not accept.
    parse_paseo_runtime_settings(runtime)
    world.settings_path.parent.mkdir(parents=True)
    world.settings_path.write_text(
        json.dumps(
            {
                "version": 1,
                "coordinationRoot": str(root / "coordination"),
                "workspaceRoot": str(root / "projects"),
                "transcriptRoot": str(root / "tool-logs"),
                "repositories": {},
                "dashboard": {"autoStart": False, "port": free_port()},
                "paseoRuntime": runtime,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return world


def _world_environment(root: Path) -> dict[str, str]:
    environment = {
        name: value
        for name, value in os.environ.items()
        if name in _KEPT_NAMES or name.startswith(_KEPT_PREFIXES)
    }
    control = root / "control"
    environment.update(
        {
            "HOME": str(root / "actor-home"),
            "XDG_CONFIG_HOME": str(control / "config"),
            "XDG_DATA_HOME": str(control / "data"),
            "XDG_STATE_HOME": str(control / "state"),
            "XDG_CACHE_HOME": str(control / "cache"),
            "TMPDIR": str(control / "tmp"),
            "PYTHONPYCACHEPREFIX": str(control / "pycache"),
            "NPM_CONFIG_USERCONFIG": str(control / "npmrc"),
            "NPM_CONFIG_GLOBALCONFIG": str(control / "global.npmrc"),
            "NPM_CONFIG_CACHE": str(control / "cache" / "npm"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_OPTIONAL_LOCKS": "0",
        }
    )
    return environment


@contextmanager
def world_environment(world: LiveWorld) -> Iterator[None]:
    """The test process sees the world's environment while it talks to the world's host."""
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(world.environment)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _record(world: LiveWorld, name: str, row: dict[str, Any]) -> None:
    with (world.receipts / f"{name}.jsonl").open("a", encoding="utf-8") as receipts:
        receipts.write(json.dumps({"at": datetime.now(UTC).isoformat(), **row}) + "\n")


def _credential_source() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".claude" / ".credentials.json"


def copy_claude_credential(world: LiveWorld) -> None:
    """Copy the actor's login into the world, only with at least an hour of validity left."""
    source = _credential_source()
    if not source.is_file():
        raise LiveWorldError(f"no Claude login to copy at {source}")
    expires_ms = json.loads(source.read_text(encoding="utf-8"))["claudeAiOauth"]["expiresAt"]
    left = expires_ms / 1000 - time.time()
    if left < _CREDENTIAL_MINIMUM_SECONDS:
        raise LiveWorldError(
            f"the Claude login at {source} has {int(left // 60)} minutes left, under the hour a "
            "live run needs; refresh it in a Claude session and run again"
        )
    world.credential.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, world.credential)
    world.credential.chmod(0o600)
    _record(world, "credentials", _credential_facts(world.credential, "copied"))


def remove_claude_credential(world: LiveWorld) -> None:
    if world.credential.exists():
        world.credential.unlink()
    _record(world, "credentials", _credential_facts(world.credential, "removed"))
    if world.credential.exists():
        raise LiveWorldError(f"the credential copy {world.credential} is still present")


def _credential_facts(path: Path, action: str) -> dict[str, Any]:
    present = path.is_file()
    status = path.stat() if present else None
    return {
        "action": action,
        "path": str(path),
        "present": present,
        "size": status.st_size if status else None,
        "mode": oct(status.st_mode & 0o777) if status else None,
    }


def run_host_command(world: LiveWorld, operation: str, timeout: int) -> dict[str, Any]:
    """`agents-remember paseo <operation>` on the world's settings, in the world's environment."""
    argv = [
        str(_CHECKOUT / "mcp/.venv/bin/python"),
        "-P",
        "-c",
        _CLI,
        "paseo",
        operation,
        "--config",
        str(world.settings_path),
    ]
    environment = {**world.environment, "PYTHONPATH": str(_CHECKOUT / "mcp/src")}
    done = subprocess.run(
        argv,
        cwd=world.root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    _record(
        world,
        f"host-{operation}",
        {"argv": argv, "exitCode": done.returncode, "stdout": done.stdout, "stderr": done.stderr},
    )
    try:
        result = json.loads(done.stdout)
    except ValueError as error:
        raise LiveWorldError(f"paseo {operation} gave no JSON; see {world.receipts}") from error
    if done.returncode or not isinstance(result, dict) or result.get("ok") is not True:
        raise LiveWorldError(f"paseo {operation} failed; see {world.receipts}")
    return result


def start_world(world: LiveWorld) -> dict[str, Any]:
    copy_claude_credential(world)
    return run_host_command(world, "provision", _PROVISION_SECONDS)


def stop_world(world: LiveWorld) -> None:
    """Stop the host; end and name every process that still names the world, stop or no stop."""
    failures: list[str] = []
    survivors: list[dict[str, Any]] = []
    left: list[dict[str, Any]] = []
    # Each step runs whatever the one before it did: a failed stop still removes the credential
    # copy, and a failed removal still leaves the leftover processes found and ended.
    try:
        try:
            run_host_command(world, "stop", _STOP_SECONDS)
        except (LiveWorldError, OSError, subprocess.SubprocessError) as error:
            failures.append(f"stop failure {error}")
        finally:
            try:
                remove_claude_credential(world)
            except (LiveWorldError, OSError) as error:
                failures.append(f"credential removal failure {error}")
    finally:
        survivors = processes_naming(world.root)
        left = end_processes(world.root, survivors)
    if failures or survivors:
        raise LiveWorldError(
            f"the world's stop did not end cleanly: {'; '.join(failures) or 'stop ran'}; "
            f"processes that outlived it and were ended {survivors}; still running after the "
            f"kill {left}"
        )


def end_processes(root: Path, survivors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """End the world's leftover processes; only a process that still names the world is signalled."""
    for survivor in survivors:
        _signal_if_still_naming(root, survivor["pid"], signal.SIGTERM)
    if _gone(root, _SURVIVOR_GRACE_SECONDS):
        return []
    for survivor in processes_naming(root):
        _signal_if_still_naming(root, survivor["pid"], signal.SIGKILL)
    _gone(root, _SURVIVOR_GRACE_SECONDS)
    return processes_naming(root)


def _gone(root: Path, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while processes_naming(root):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.2)
    return True


def _signal_if_still_naming(root: Path, pid: int, number: int) -> None:
    # The id is checked again just before the signal, so a reused process id is never signalled.
    if any(process["pid"] == pid for process in processes_naming(root)):
        with suppress(ProcessLookupError):
            os.kill(pid, number)


def processes_naming(root: Path) -> list[dict[str, Any]]:
    """Every process whose command line, working folder or environment names the world."""
    marker = str(root).encode()
    # The scanning process and the processes that started it may name the world on their own
    # command line (a runner given the world's path); they are the caller, not survivors.
    callers = _ancestors(os.getpid())
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) in callers:
            continue
        try:
            command = (entry / "cmdline").read_bytes()
            environment = (entry / "environ").read_bytes()
            folder = os.readlink(entry / "cwd").encode()
        except OSError:
            continue
        if marker in command or marker in environment or folder.startswith(marker):
            found.append({"pid": int(entry.name), "cmdline": command.replace(b"\0", b" ").decode()})
    return found


def _ancestors(pid: int) -> set[int]:
    chain = set()
    while pid > 1 and pid not in chain:
        chain.add(pid)
        try:
            status = (Path("/proc") / str(pid) / "status").read_text()
        except OSError:
            break
        pid = next(
            (int(line.split()[1]) for line in status.splitlines() if line.startswith("PPid:")), 0
        )
    return chain


def register_seat(world: LiveWorld, agent_id: str, role: str) -> None:
    """Name a seat in the plugin's role record, as a role start does, before its first turn."""
    record = {"role": role, "task": "L69-LIVE", "reportPath": str(world.root / f"{role}.md")}
    if not publish_role_agent(world.home, agent_id, record):
        raise LiveWorldError(f"the role record did not take seat {agent_id}")


def stub_server(world: LiveWorld, recipient: str) -> dict[str, Any]:
    """The stand-in `agents-remember-task` server a seat hands off through."""
    return {
        "type": "stdio",
        "command": sys.executable,
        "args": ["-I", str(_STUB)],
        "env": {
            "LIVE_HOST_STUB_CALLS": str(world.root / "stub-calls.jsonl"),
            "LIVE_HOST_STUB_RECIPIENT": recipient,
        },
    }


def stub_calls(world: LiveWorld) -> list[dict[str, Any]]:
    path = world.root / "stub-calls.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def turn_end_rows(world: LiveWorld, agent_id: str) -> list[dict[str, Any]]:
    if not world.turn_ends.is_file():
        return []
    rows = [json.loads(line) for line in world.turn_ends.read_text(encoding="utf-8").splitlines()]
    return [row for row in rows if row.get("agent") == agent_id]


def wait_for(read: Any, done: Any, seconds: float, what: str) -> Any:
    """Poll `read` until `done(value)`; the deadline failure names what never happened."""
    deadline = time.monotonic() + seconds
    while True:
        value = read()
        if done(value):
            return value
        if time.monotonic() > deadline:
            raise LiveWorldError(f"{what} did not happen within {seconds:g} s; last read {value!r}")
        time.sleep(1)
