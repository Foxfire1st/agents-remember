"""Live MCP server binding records, process ancestry, and harness root discovery (L51-R1)."""

from __future__ import annotations

import errno
import importlib.util
import json
import os
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Literal

import agents_remember
import pytest
from agents_remember.application.agent_binding import AGENT_ID_VARIABLE, AgentBinding
from agents_remember.cli.paseo_launch import tool_server_definition
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.mcp import server as mcp_server
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.serving import server_bindings as bindings
from agents_remember.serving import server_registry as registry
from agents_remember.serving.build_info import ServingBuild

_AGENT_ID = "3b7c1d2e-5f4a-4c6b-9d8e-0a1b2c3d4e5f"
_REQUEST_ID = "9f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
_REPO = "agents-remember"


def _stat_line(pid: int, *, ppid: int, start: str, comm: str = "proc") -> str:
    # Fields after '(comm)': [0]=state, [1]=ppid, [2..18]=17 placeholders, [19]=starttime.
    middle = " ".join(["0"] * 17)
    return f"{pid} ({comm}) S {ppid} {middle} {start}\n"


@dataclass(frozen=True)
class _FakeProc:
    ppid: int
    start: str
    comm: str = "proc"
    environ: dict[str, str] | None = None
    cmdline: list[str] | None = None


def _write_proc_entry(proc_root: Path, pid: int, spec: _FakeProc) -> None:
    proc_dir = proc_root / str(pid)
    proc_dir.mkdir(parents=True, exist_ok=True)
    (proc_dir / "stat").write_text(
        _stat_line(pid, ppid=spec.ppid, start=spec.start, comm=spec.comm)
    )
    if spec.environ is not None:
        raw_env = b"\x00".join(f"{key}={value}".encode() for key, value in spec.environ.items())
        if raw_env:
            raw_env += b"\x00"
        (proc_dir / "environ").write_bytes(raw_env)
    if spec.cmdline is not None:
        raw_cmd = b"\x00".join(part.encode() for part in spec.cmdline)
        if raw_cmd:
            raw_cmd += b"\x00"
        (proc_dir / "cmdline").write_bytes(raw_cmd)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> McpRuntimeConfig:
    package = tmp_path / "package"
    package.mkdir()
    (package / "__init__.py").write_text("value = 'A'\n")
    build = ServingBuild(
        version="test",
        commit=None,
        booted_at="2026-11-25T00:00:00Z",
        source_digest="sha256:test",
        package_root=str(package),
    )
    config = McpRuntimeConfig(
        config_path=tmp_path / "settings.json",
        coordination_root=tmp_path / "coordination",
        workspace_root=tmp_path,
        transcript_root=tmp_path / "logs",
    )
    monkeypatch.setattr(registry, "process_serving_build", lambda: build)
    monkeypatch.setattr(registry.atexit, "register", lambda _cleanup: None)
    monkeypatch.setattr(bindings.atexit, "register", lambda _cleanup: None)
    return config


def _worker_binding(tmp_path: Path) -> AgentBinding:
    return AgentBinding(
        agent_id=_AGENT_ID,
        role="worker",
        request_id=_REQUEST_ID,
        report_path=str(tmp_path / "report.md"),
        sprint_ref=TaskDocumentRef(repository=_REPO, path="sprint/task.json"),
        master_ref=TaskDocumentRef(repository=_REPO, path="master/task.json"),
        task_ref=TaskDocumentRef(repository=_REPO, path="master/leaf.json"),
    )


def test_register_and_cleanup_bound_unbound_and_unreadable_records(
    world: McpRuntimeConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    retained: list[object] = []
    monkeypatch.setattr(bindings.atexit, "register", retained.append)
    monkeypatch.setattr(
        bindings.atexit,
        "unregister",
        lambda callback: retained.remove(callback) if callback in retained else None,
    )
    payload = bindings.BoundIdentityPayload(
        agentId=_AGENT_ID,
        requestId=_REQUEST_ID,
        role="worker",
        sprintDocumentRef={"repository": _REPO, "path": "sprint/task.json"},
        masterDocumentRef={"repository": _REPO, "path": "master/task.json"},
        taskDocumentRef={"repository": _REPO, "path": "master/leaf.json"},
    )
    cases: tuple[
        tuple[
            Literal["bound", "unbound", "unreadable"],
            bindings.BoundIdentityPayload | None,
            str | None,
        ],
        ...,
    ] = (
        ("bound", payload, None),
        ("unbound", None, None),
        ("unreadable", None, "The agent binding of this tool server has no AR_ROLE."),
    )
    record_path = bindings.bindings_directory(world) / f"{os.getpid()}.json"
    for state, binding_payload, reason in cases:
        cleanup = bindings.register_server_binding(
            world,
            binding_state=state,
            binding=binding_payload,
            unreadable_reason=reason,
        )
        assert record_path.is_file()
        assert retained == [cleanup]
        live = bindings.live_server_bindings(world)
        assert len(live) == 1
        record = live[0]
        assert record.pid == os.getpid()
        assert record.parentPid == os.getppid()
        assert record.configPath == str(world.config_path)
        assert record.bindingState == state
        assert record.binding == binding_payload
        assert record.unreadableReason == reason
        if os.getppid() > 1:
            assert record.ancestors and record.ancestors[0].pid == os.getppid()
        cleanup()
        cleanup()
        assert not record_path.exists()
        assert retained == []
        assert bindings.live_server_bindings(world) == []


@pytest.mark.parametrize("mode", ["bound", "unbound", "unreadable"])
def test_run_server_registers_and_cleans_up_both_records(
    world: McpRuntimeConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    for key in list(os.environ):
        if key.startswith("AR_"):
            monkeypatch.delenv(key, raising=False)
    if mode == "bound":
        for key, value in _worker_binding(tmp_path).environment().items():
            monkeypatch.setenv(key, value)
    elif mode == "unreadable":
        monkeypatch.setenv(AGENT_ID_VARIABLE, "not-a-uuid")

    observed: list[bindings.ServerBindingRecord] = []
    server_path = world.coordination_root / "runtime" / "servers" / f"{os.getpid()}.json"
    binding_path = bindings.bindings_directory(world) / f"{os.getpid()}.json"

    class _FakeServer:
        def run(self) -> None:
            assert server_path.is_file()
            assert binding_path.is_file()
            observed.extend(bindings.live_server_bindings(world))

    monkeypatch.setattr(mcp_server, "create_server", lambda _config: _FakeServer())
    mcp_server.run_server(world)

    assert len(observed) == 1
    record = observed[0]
    assert record.bindingState == mode
    if mode == "bound":
        assert record.binding is not None
        assert record.binding.agentId == _AGENT_ID
        assert record.binding.requestId == _REQUEST_ID
        assert record.binding.role == "worker"
        assert record.binding.taskDocumentRef == {
            "repository": _REPO,
            "path": "master/leaf.json",
        }
        assert record.unreadableReason is None
    elif mode == "unbound":
        assert record.binding is None
        assert record.unreadableReason is None
    else:
        assert record.binding is None
        assert record.unreadableReason and AGENT_ID_VARIABLE in record.unreadableReason
    assert not server_path.exists()
    assert not binding_path.exists()


def test_run_server_cleans_up_both_records_when_server_raises(
    world: McpRuntimeConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    server_path = world.coordination_root / "runtime" / "servers" / f"{os.getpid()}.json"
    binding_path = bindings.bindings_directory(world) / f"{os.getpid()}.json"

    class _FailingServer:
        def run(self) -> None:
            assert server_path.is_file() and binding_path.is_file()
            raise RuntimeError("transport failed")

    monkeypatch.setattr(mcp_server, "create_server", lambda _config: _FailingServer())
    with pytest.raises(RuntimeError, match="transport failed"):
        mcp_server.run_server(world)
    assert not server_path.exists()
    assert not binding_path.exists()


def test_older_server_inventory_sees_only_pid_record_unchanged(
    world: McpRuntimeConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """L51-R1 compatibility: runtime/servers/<pid>.json stays untouched by binding records."""
    for key, value in _worker_binding(tmp_path).environment().items():
        monkeypatch.setenv(key, value)

    servers_dir = world.coordination_root / "runtime" / "servers"
    expected_server_file = servers_dir / f"{os.getpid()}.json"
    checked = False

    class _CheckingServer:
        def run(self) -> None:
            nonlocal checked
            assert sorted(servers_dir.glob("*.json")) == [expected_server_file]
            inventory = registry.server_inventory(world)
            assert len(inventory) == 1
            assert inventory[0].pid == os.getpid()
            assert inventory[0].role == "mcp"
            live_bindings = bindings.live_server_bindings(world)
            assert len(live_bindings) == 1
            assert live_bindings[0].bindingState == "bound"
            checked = True

    monkeypatch.setattr(mcp_server, "create_server", lambda _config: _CheckingServer())
    mcp_server.run_server(world)
    assert checked is True


def test_dead_and_recycled_pid_reclamation_at_two_population_sizes(
    world: McpRuntimeConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc_root = world.workspace_root / "fake-proc"
    proc_root.mkdir()
    monkeypatch.setattr(bindings, "PROC_ROOT", proc_root)
    live_pids: dict[int, str] = {}

    def _fake_kill(pid: int, _sig: int) -> None:
        if pid not in live_pids:
            raise ProcessLookupError(pid)

    monkeypatch.setattr(bindings.os, "kill", _fake_kill)
    directory = bindings.bindings_directory(world)
    directory.mkdir(parents=True)
    (directory / "corrupt.json").write_text("not json")
    (directory / "other-schema.json").write_text(json.dumps({"unexpected": True}))

    for population in (4, 16):
        live_pids.clear()
        for index in range(population):
            live_pid = population * 1000 + index
            dead_pid = population * 2000 + index
            recycled_pid = population * 3000 + index
            live_pids[live_pid] = f"start-{live_pid}"
            live_pids[recycled_pid] = f"new-start-{recycled_pid}"
            _write_proc_entry(proc_root, live_pid, _FakeProc(ppid=1, start=f"start-{live_pid}"))
            _write_proc_entry(
                proc_root, recycled_pid, _FakeProc(ppid=1, start=f"new-start-{recycled_pid}")
            )

            for pid, start_token, filename in (
                (live_pid, f"start-{live_pid}", f"{live_pid}.json"),
                (dead_pid, f"dead-{dead_pid}", f"{dead_pid}.json"),
                (recycled_pid, f"stale-start-{recycled_pid}", f"recycled-{recycled_pid}.json"),
            ):
                record = bindings.ServerBindingRecord(
                    pid=pid,
                    processStart=start_token,
                    startedAt="2026-11-25T00:00:00Z",
                    configPath=str(world.config_path),
                    parentPid=1,
                    parentProcessStart=None,
                    ancestors=[],
                    bindingState="unbound",
                )
                (directory / filename).write_text(record.model_dump_json())

        returned = bindings.live_server_bindings(world)
        assert len(returned) == population
        assert {item.pid for item in returned} == {
            population * 1000 + index for index in range(population)
        }
        # Only the live records plus the two untouched non-record files remain on disk.
        assert len(list(directory.glob("*.json"))) == population + 2

        live_pids.clear()
        assert bindings.live_server_bindings(world) == []
        assert sorted(path.name for path in directory.glob("*.json")) == [
            "corrupt.json",
            "other-schema.json",
        ]


def test_registration_write_failures_logged_once_without_stopping_server(
    world: McpRuntimeConfig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(bindings, "_WARNINGS", bindings._BindingWarnings())

    def _fail(_path: Path, _text: str) -> None:
        raise OSError("read-only binding registry")

    monkeypatch.setattr(bindings, "atomic_write_text", _fail)
    first = bindings.register_server_binding(world, binding_state="unbound")
    second = bindings.register_server_binding(world, binding_state="unbound")
    assert caplog.text.count("could not be written") == 1
    first()
    second()


def test_process_ancestors_handles_depth_limit_cycles_parens_and_absent_proc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    monkeypatch.setattr(bindings, "PROC_ROOT", proc_root)

    # 10-deep chain: 110 -> 109 -> ... -> 101 -> 1.
    for pid in range(101, 111):
        parent = 1 if pid == 101 else pid - 1
        comm = "weird (comm) name" if pid == 109 else f"p{pid}"
        _write_proc_entry(proc_root, pid, _FakeProc(ppid=parent, start=f"t{pid}", comm=comm))
    ancestors = bindings.process_ancestors(110)
    assert len(ancestors) == bindings.BINDING_ANCESTOR_LIMIT
    assert [(item.pid, item.processStart) for item in ancestors] == [
        (109 - offset, f"t{109 - offset}") for offset in range(bindings.BINDING_ANCESTOR_LIMIT)
    ]

    # Cycle: 200 -> 201 -> 200 terminates cleanly.
    _write_proc_entry(proc_root, 200, _FakeProc(ppid=201, start="t200"))
    _write_proc_entry(proc_root, 201, _FakeProc(ppid=200, start="t201"))
    cycle = bindings.process_ancestors(200)
    assert [(item.pid, item.processStart) for item in cycle] == [(201, "t201")]

    # Absent procfs: non-self returns [], self keeps immediate parent if > 1.
    monkeypatch.setattr(bindings, "PROC_ROOT", tmp_path / "no-such-proc")
    assert bindings.proc_available() is False
    assert bindings.process_start(110) is None
    assert bindings.process_ancestors(110) == []
    expected_self = (
        [bindings.ProcessAncestor(pid=os.getppid(), processStart=None)] if os.getppid() > 1 else []
    )
    assert bindings.process_ancestors(os.getpid()) == expected_self


def test_harness_root_pids_absent_proc_and_synthetic_proc_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bindings, "PROC_ROOT", tmp_path / "missing-proc")
    assert bindings.harness_root_pids(_AGENT_ID) is None

    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    monkeypatch.setattr(bindings, "PROC_ROOT", proc_root)
    (proc_root / "cpuinfo").write_text("processor: 0\n")

    # Root harness process (kept).
    _write_proc_entry(
        proc_root,
        100,
        _FakeProc(
            ppid=1,
            start="s100",
            environ={"PASEO_AGENT_ID": _AGENT_ID, "HOME": "/tmp"},
            cmdline=["node", "/opt/claude/cli.js"],
        ),
    )
    # Child of matching harness root (excluded because parent 100 is in matching set).
    _write_proc_entry(
        proc_root,
        101,
        _FakeProc(
            ppid=100,
            start="s101",
            environ={"PASEO_AGENT_ID": _AGENT_ID},
            cmdline=["bash", "-c", "pytest"],
        ),
    )
    # MCP server child of harness root (excluded by cmdline marker).
    _write_proc_entry(
        proc_root,
        102,
        _FakeProc(
            ppid=100,
            start="s102",
            environ={"PASEO_AGENT_ID": _AGENT_ID},
            cmdline=["python", "-P", "-m", "agents_remember.mcp", "--config", "/tmp/s.json"],
        ),
    )
    # Standalone MCP server carrying PASEO_AGENT_ID (still excluded by cmdline marker).
    _write_proc_entry(
        proc_root,
        103,
        _FakeProc(
            ppid=1,
            start="s103",
            environ={"PASEO_AGENT_ID": _AGENT_ID},
            cmdline=["python", "-P", "-m", "agents_remember.mcp", "--config", "/tmp/s.json"],
        ),
    )
    # Different variable name and prefix-colliding value (both excluded).
    _write_proc_entry(
        proc_root,
        104,
        _FakeProc(
            ppid=1,
            start="s104",
            environ={"AR_PASEO_AGENT_ID": _AGENT_ID},
            cmdline=["node", "other"],
        ),
    )
    _write_proc_entry(
        proc_root,
        105,
        _FakeProc(
            ppid=1,
            start="s105",
            environ={"PASEO_AGENT_ID": f"{_AGENT_ID}-extra"},
            cmdline=["node", "other"],
        ),
    )
    # Second independent root whose parent 50 does not carry PASEO_AGENT_ID (kept).
    _write_proc_entry(
        proc_root,
        50,
        _FakeProc(
            ppid=1,
            start="s50",
            environ={"PATH": "/usr/bin"},
            cmdline=["paseo-daemon"],
        ),
    )
    _write_proc_entry(
        proc_root,
        106,
        _FakeProc(
            ppid=50,
            start="s106",
            environ={"PASEO_AGENT_ID": _AGENT_ID},
            cmdline=["codex", "exec"],
        ),
    )

    roots = bindings.harness_root_pids(_AGENT_ID)
    assert roots == [
        bindings.ProcessAncestor(pid=100, processStart="s100"),
        bindings.ProcessAncestor(pid=106, processStart="s106"),
    ]
    assert bindings.harness_root_pids("") == []


def _forwarder_module() -> ModuleType:
    """The forwarder as a harness runs it: loaded by its path, outside the product's packages."""

    path = Path(agents_remember.__file__).resolve().parent / "mcp" / "seat" / "forwarder.py"
    spec = importlib.util.spec_from_file_location("_ar_seat_forwarder_markers", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_harness_root_pids_excludes_seat_forwarder_and_detached_serve_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each marker keeps its own process out of the harness roots.

    The command lines are the product's own: the launch's tool-server definition for the forwarder
    and the forwarder's builder for the seat server. Each case is one where the process would be a
    root without its marker, which the end of the test shows by taking each marker away.
    """

    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    monkeypatch.setattr(bindings, "PROC_ROOT", proc_root)
    settings = tmp_path / "settings.json"
    binding = AgentBinding(
        agent_id=_AGENT_ID, role="worker", request_id=_REQUEST_ID, report_path="/tmp/report.md"
    )
    definition = tool_server_definition(settings, binding)
    forwarder_command = [definition["command"], *definition["args"]]
    forwarder = _forwarder_module()
    seat = forwarder.Seat({"--seat": _AGENT_ID, "--config": str(settings)})
    seat.path = str(tmp_path / "seat.sock")
    server_command = forwarder.server_command(seat, 4)
    seat_env = {"PASEO_AGENT_ID": _AGENT_ID}

    # The harness root (kept) and the forwarder it started.
    _write_proc_entry(
        proc_root, 200, _FakeProc(ppid=1, start="s200", environ=seat_env, cmdline=["codex", "exec"])
    )
    _write_proc_entry(
        proc_root,
        201,
        _FakeProc(ppid=200, start="s201", environ=seat_env, cmdline=forwarder_command),
    )
    # A forwarder whose parent does not carry the seat's variable, as a harness that keeps it from
    # its own environment and gives it to the tool server: a root but for the forwarder's marker.
    _write_proc_entry(
        proc_root, 300, _FakeProc(ppid=1, start="s300", environ={}, cmdline=["node", "harness"])
    )
    _write_proc_entry(
        proc_root,
        301,
        _FakeProc(ppid=300, start="s301", environ=seat_env, cmdline=forwarder_command),
    )
    # Detached seat servers, reparented to PID 1 and to a systemd --user subreaper: roots but for
    # the seat server's marker.
    _write_proc_entry(
        proc_root, 202, _FakeProc(ppid=1, start="s202", environ=seat_env, cmdline=server_command)
    )
    _write_proc_entry(
        proc_root, 55, _FakeProc(ppid=1, start="s55", environ={}, cmdline=["systemd", "--user"])
    )
    _write_proc_entry(
        proc_root, 203, _FakeProc(ppid=55, start="s203", environ=seat_env, cmdline=server_command)
    )

    assert bindings.harness_root_pids(_AGENT_ID) == [
        bindings.ProcessAncestor(pid=200, processStart="s200")
    ]
    markers = bindings._MCP_SERVER_CMDLINE_MARKERS
    for taken, exposed in (
        (b"agents_remember/mcp/seat/forwarder.py", [200, 301]),
        (b"agents_remember/mcp/seat/serve.py", [200, 202, 203]),
    ):
        assert taken in markers
        monkeypatch.setattr(
            bindings, "_MCP_SERVER_CMDLINE_MARKERS", tuple(m for m in markers if m != taken)
        )
        roots = bindings.harness_root_pids(_AGENT_ID)
        assert roots is not None
        assert [root.pid for root in roots] == exposed
    monkeypatch.setattr(bindings, "_MCP_SERVER_CMDLINE_MARKERS", markers)


def test_detached_binding_record_serialization_keeps_plain_json_compatible(
    world: McpRuntimeConfig,
) -> None:
    record_path = bindings.bindings_directory(world) / f"{os.getpid()}.json"
    plain_cleanup = bindings.register_server_binding(world, binding_state="unbound")
    try:
        raw_plain = json.loads(record_path.read_text(encoding="utf-8"))
        assert "detached" not in raw_plain
        live_plain = bindings.live_server_bindings(world)
        assert len(live_plain) == 1 and live_plain[0].detached is False
    finally:
        plain_cleanup()

    detached_cleanup = bindings.register_server_binding(
        world, binding_state="unbound", detached=True
    )
    try:
        raw_detached = json.loads(record_path.read_text(encoding="utf-8"))
        assert raw_detached["detached"] is True
        live_detached = bindings.live_server_bindings(world)
        assert len(live_detached) == 1 and live_detached[0].detached is True
    finally:
        detached_cleanup()


def test_check_record_ancestors_for_foreign_seat_handles_neutral_foreign_pid_reuse_and_uid_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L80-R2: ancestor guard covers seat-neutral, foreign, PID-reuse, and same-UID readability."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    monkeypatch.setattr(bindings, "PROC_ROOT", proc_root)
    other_seat = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"

    def _record(
        parent_pid: int,
        parent_start: str | None,
        ancestors: list[bindings.ProcessAncestor],
    ) -> bindings.ServerBindingRecord:
        return bindings.ServerBindingRecord(
            pid=os.getpid(),
            processStart="fwd-start",
            startedAt="2026-12-02T00:00:00Z",
            configPath=str(tmp_path / "settings.json"),
            parentPid=parent_pid,
            parentProcessStart=parent_start,
            ancestors=ancestors,
            bindingState="bound",
            binding=bindings.BoundIdentityPayload(
                agentId=_AGENT_ID, requestId=_REQUEST_ID, role="worker"
            ),
        )

    # Seat-neutral same-UID daemon under root-owned system ancestor whose environ is unreadable.
    _write_proc_entry(
        proc_root, 600, _FakeProc(ppid=500, start="gw-start", environ={"PATH": "/bin"})
    )
    _write_proc_entry(
        proc_root, 500, _FakeProc(ppid=1, start="sys-start", environ={"PATH": "/bin"})
    )
    (proc_root / "500" / "environ").unlink()
    (
        proc_root / "500" / "environ"
    ).mkdir()  # Reading raises IsADirectoryError (OSError) even as root.
    uids: dict[int, int] = {600: os.getuid(), 500: os.getuid() + 1}
    monkeypatch.setattr(bindings, "_process_uid", lambda pid: uids.get(pid, os.getuid()))

    neutral = _record(
        600,
        "gw-start",
        [
            bindings.ProcessAncestor(pid=600, processStart="gw-start"),
            bindings.ProcessAncestor(pid=500, processStart="sys-start"),
        ],
    )
    assert bindings.check_record_ancestors_for_foreign_seat(neutral, _AGENT_ID) == (
        bindings.AncestorBindingCheck()
    )

    # Same-UID unreadable environ fails closed.
    uids[500] = os.getuid()
    unreadable = bindings.check_record_ancestors_for_foreign_seat(neutral, _AGENT_ID)
    assert unreadable.foreign_ancestors == ()
    assert unreadable.unreadable_reason is not None and "500" in unreadable.unreadable_reason

    # Foreign PASEO_AGENT_ID on parent or deeper ancestor is flagged immediately.
    _write_proc_entry(
        proc_root,
        700,
        _FakeProc(ppid=1, start="other-start", environ={"PASEO_AGENT_ID": other_seat}),
    )
    _write_proc_entry(proc_root, 701, _FakeProc(ppid=700, start="child-start", environ={}))
    deeper_foreign = _record(
        701,
        "child-start",
        [
            bindings.ProcessAncestor(pid=701, processStart="child-start"),
            bindings.ProcessAncestor(pid=700, processStart="other-start"),
        ],
    )
    hit = bindings.check_record_ancestors_for_foreign_seat(deeper_foreign, _AGENT_ID)
    assert hit.foreign_ancestors == ((700, other_seat),)
    assert hit.unreadable_reason is None

    # PID-reuse guard: recycled deeper ancestor (live start != recorded) is NOT env-read as foreign.
    recycled_deeper = _record(
        701,
        "child-start",
        [
            bindings.ProcessAncestor(pid=701, processStart="child-start"),
            bindings.ProcessAncestor(pid=700, processStart="older-start"),
        ],
    )
    assert bindings.check_record_ancestors_for_foreign_seat(recycled_deeper, _AGENT_ID) == (
        bindings.AncestorBindingCheck()
    )

    # Recycled direct parentPid is treated as unverifiable (unreadable_reason), never env-read.
    recycled_parent = _record(
        700,
        "older-parent-start",
        [bindings.ProcessAncestor(pid=700, processStart="older-parent-start")],
    )
    recycled_check = bindings.check_record_ancestors_for_foreign_seat(recycled_parent, _AGENT_ID)
    assert recycled_check.foreign_ancestors == ()
    assert (
        recycled_check.unreadable_reason is not None and "700" in recycled_check.unreadable_reason
    )


def _write_proc_status(proc_root: Path, pid_or_self: int | str, text: str) -> None:
    entry = proc_root / str(pid_or_self)
    entry.mkdir(parents=True, exist_ok=True)
    (entry / "status").write_text(text, encoding="utf-8")


def _binding_record_with_lineage(
    tmp_path: Path,
    parent_pid: int,
    parent_start: str | None,
    ancestors: list[bindings.ProcessAncestor],
    *,
    detached: bool = False,
) -> bindings.ServerBindingRecord:
    return bindings.ServerBindingRecord(
        pid=os.getpid(),
        processStart="srv-start",
        startedAt="2026-12-03T00:00:00Z",
        configPath=str(tmp_path / "settings.json"),
        parentPid=parent_pid,
        parentProcessStart=parent_start,
        ancestors=ancestors,
        bindingState="bound",
        binding=bindings.BoundIdentityPayload(
            agentId=_AGENT_ID, requestId=_REQUEST_ID, role="worker"
        ),
        detached=detached,
    )


def test_check_record_ancestors_skips_capability_protected_same_uid_direct_and_deeper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Capability-protected same-UID ancestors (deeper and direct parentPid) skip with disclosure."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    monkeypatch.setattr(bindings, "PROC_ROOT", proc_root)
    _write_proc_entry(proc_root, 391, _FakeProc(ppid=1, start="sup-start", environ={}))
    _write_proc_entry(proc_root, 600, _FakeProc(ppid=391, start="gw-start", environ={}))
    _write_proc_status(proc_root, 391, "Name:\tsupervisor\nCapPrm:\t0000000800000000\n")

    eacces_paths = {proc_root / "391" / "environ"}
    real_read_bytes = Path.read_bytes

    def _read_bytes(self: Path) -> bytes:
        if self in eacces_paths:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _read_bytes)
    uids: dict[int, int] = {391: os.getuid(), 600: os.getuid()}
    monkeypatch.setattr(bindings, "_process_uid", lambda pid: uids.get(pid, os.getuid()))

    # Deeper capability-protected ancestor with absent PROC_ROOT/self/status (CapEff fallback 0).
    deeper = _binding_record_with_lineage(
        tmp_path,
        600,
        "gw-start",
        [
            bindings.ProcessAncestor(pid=600, processStart="gw-start"),
            bindings.ProcessAncestor(pid=391, processStart="sup-start"),
        ],
    )
    assert bindings.check_record_ancestors_for_foreign_seat(deeper, _AGENT_ID) == (
        bindings.AncestorBindingCheck(skipped_ancestors=((391, "capability-protected"),))
    )

    # Explicit reader CapEff=0 and direct parentPid capability-protected (detached reparented).
    _write_proc_status(proc_root, "self", "Name:\tpython\nCapEff:\t0000000000000000\n")
    direct = _binding_record_with_lineage(
        tmp_path,
        391,
        "sup-start",
        [bindings.ProcessAncestor(pid=391, processStart="sup-start")],
        detached=True,
    )
    assert bindings.check_record_ancestors_for_foreign_seat(direct, _AGENT_ID) == (
        bindings.AncestorBindingCheck(skipped_ancestors=((391, "capability-protected"),))
    )

    # Non-same-UID ancestor stays silently skipped (never disclosed as capability-protected).
    uids[391] = os.getuid() + 1
    assert bindings.check_record_ancestors_for_foreign_seat(direct, _AGENT_ID) == (
        bindings.AncestorBindingCheck()
    )


def test_check_record_ancestors_fails_closed_on_zero_subset_malformed_and_non_eacces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zero/subset CapPrm, unreadable/malformed status, and non-EACCES OSError all fail closed."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    monkeypatch.setattr(bindings, "PROC_ROOT", proc_root)
    _write_proc_entry(proc_root, 391, _FakeProc(ppid=1, start="sup-start", environ={}))
    _write_proc_entry(proc_root, 600, _FakeProc(ppid=391, start="gw-start", environ={}))
    monkeypatch.setattr(bindings, "_process_uid", lambda _pid: os.getuid())

    byte_errors: dict[Path, BaseException] = {
        proc_root / "391" / "environ": PermissionError(errno.EACCES, "Permission denied"),
    }
    real_read_bytes = Path.read_bytes

    def _read_bytes(self: Path) -> bytes:
        if self in byte_errors:
            raise byte_errors[self]
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _read_bytes)
    deeper = _binding_record_with_lineage(
        tmp_path,
        600,
        "gw-start",
        [
            bindings.ProcessAncestor(pid=600, processStart="gw-start"),
            bindings.ProcessAncestor(pid=391, processStart="sup-start"),
        ],
    )

    for target_status, self_status in (
        ("CapPrm:\t0000000000000000\n", "CapEff:\t0000000000000000\n"),
        ("CapPrm:\t0000000800000000\n", "CapEff:\t0000000800000000\n"),
        ("CapPrm:\t0000000800000000\n", "CapEff:\t0000000c00000000\n"),
        ("Name:\tno-cap-line\n", "CapEff:\t0000000000000000\n"),
        ("CapPrm:\tnot-hex\n", "CapEff:\t0000000000000000\n"),
        ("CapPrm:\t0x0000000800000000\n", "CapEff:\t0000000000000000\n"),
        ("CapPrm:\t-1\n", "CapEff:\t0000000000000000\n"),
        ("CapPrm:\t0000000800000000\nCapPrm:\t0000000800000000\n", "CapEff:\t0000000000000000\n"),
        ("CapPrm:\t0000000800000000\n", "CapEff:\tbad-hex\n"),
    ):
        _write_proc_status(proc_root, 391, target_status)
        _write_proc_status(proc_root, "self", self_status)
        res = bindings.check_record_ancestors_for_foreign_seat(deeper, _AGENT_ID)
        assert res.skipped_ancestors == () and res.unreadable_reason is not None

    # Unreadable /proc/<pid>/status (directory) and non-PermissionError OSError fail closed.
    (proc_root / "391" / "status").unlink()
    (proc_root / "391" / "status").mkdir()
    _write_proc_status(proc_root, "self", "CapEff:\t0000000000000000\n")
    res_dir = bindings.check_record_ancestors_for_foreign_seat(deeper, _AGENT_ID)
    assert res_dir.skipped_ancestors == () and res_dir.unreadable_reason is not None
    (proc_root / "391" / "status").rmdir()

    _write_proc_status(proc_root, 391, "CapPrm:\t0000000800000000\n")
    byte_errors[proc_root / "391" / "environ"] = OSError(errno.EIO, "I/O error")
    res_eio = bindings.check_record_ancestors_for_foreign_seat(deeper, _AGENT_ID)
    assert res_eio.skipped_ancestors == () and res_eio.unreadable_reason is not None


def test_check_record_ancestors_fails_closed_on_midcheck_recycle_and_foreign_neighbors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PID recycled between environ and status refuses; foreign neighbors refuse and keep skip."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    monkeypatch.setattr(bindings, "PROC_ROOT", proc_root)
    other_seat = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    _write_proc_entry(proc_root, 391, _FakeProc(ppid=1, start="sup-start", environ={}))
    _write_proc_entry(proc_root, 600, _FakeProc(ppid=391, start="gw-start", environ={}))
    _write_proc_status(proc_root, 391, "CapPrm:\t0000000800000000\n")
    _write_proc_status(proc_root, "self", "CapEff:\t0000000000000000\n")
    monkeypatch.setattr(bindings, "_process_uid", lambda _pid: os.getuid())

    on_status_read: list[str] = []
    real_read_bytes = Path.read_bytes
    real_read_text = Path.read_text

    def _read_bytes(self: Path) -> bytes:
        if self == proc_root / "391" / "environ":
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real_read_bytes(self)

    def _read_text(self: Path, *args: object, **kwargs: object) -> str:
        text = real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]
        if on_status_read and self == proc_root / "391" / "status":
            (proc_root / "391" / "stat").write_text(
                _stat_line(391, ppid=1, start=on_status_read.pop(0)), encoding="utf-8"
            )
        return text

    monkeypatch.setattr(Path, "read_bytes", _read_bytes)
    monkeypatch.setattr(Path, "read_text", _read_text)

    deeper = _binding_record_with_lineage(
        tmp_path,
        600,
        "gw-start",
        [
            bindings.ProcessAncestor(pid=600, processStart="gw-start"),
            bindings.ProcessAncestor(pid=391, processStart="sup-start"),
        ],
    )
    direct = _binding_record_with_lineage(
        tmp_path,
        391,
        "sup-start",
        [bindings.ProcessAncestor(pid=391, processStart="sup-start")],
        detached=True,
    )

    on_status_read.append("recycled-direct")
    res_recycled_direct = bindings.check_record_ancestors_for_foreign_seat(direct, _AGENT_ID)
    assert res_recycled_direct.skipped_ancestors == ()
    assert (
        res_recycled_direct.unreadable_reason is not None
        and "recycled" in res_recycled_direct.unreadable_reason
    )
    (proc_root / "391" / "stat").write_text(_stat_line(391, ppid=1, start="sup-start"))

    on_status_read.append("recycled-deeper")
    res_recycled_deeper = bindings.check_record_ancestors_for_foreign_seat(deeper, _AGENT_ID)
    assert res_recycled_deeper.skipped_ancestors == ()
    assert res_recycled_deeper.unreadable_reason is not None
    (proc_root / "391" / "stat").write_text(_stat_line(391, ppid=1, start="sup-start"))

    # Foreign PASEO_AGENT_ID below or above a capability-protected ancestor refuses and keeps skip.
    _write_proc_entry(
        proc_root,
        600,
        _FakeProc(ppid=391, start="gw-start", environ={"PASEO_AGENT_ID": other_seat}),
    )
    below_hit = bindings.check_record_ancestors_for_foreign_seat(deeper, _AGENT_ID)
    assert below_hit.foreign_ancestors == ((600, other_seat),)
    assert below_hit.skipped_ancestors == ((391, "capability-protected"),)

    _write_proc_entry(proc_root, 600, _FakeProc(ppid=391, start="gw-start", environ={}))
    _write_proc_entry(
        proc_root,
        200,
        _FakeProc(ppid=1, start="top-start", environ={"PASEO_AGENT_ID": other_seat}),
    )
    above = _binding_record_with_lineage(
        tmp_path,
        600,
        "gw-start",
        [
            bindings.ProcessAncestor(pid=600, processStart="gw-start"),
            bindings.ProcessAncestor(pid=391, processStart="sup-start"),
            bindings.ProcessAncestor(pid=200, processStart="top-start"),
        ],
    )
    above_hit = bindings.check_record_ancestors_for_foreign_seat(above, _AGENT_ID)
    assert above_hit.foreign_ancestors == ((200, other_seat),)
    assert above_hit.skipped_ancestors == ((391, "capability-protected"),)
