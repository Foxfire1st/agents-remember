"""Loaded Python identity, on-demand currentness, and live server inventory."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from agents_remember.application.agent_binding import AgentBinding
from agents_remember.application.tool_answer_log import tool_call_context
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.mcp import serving_way
from agents_remember.mcp.seat import place
from agents_remember.mcp.tools import core as core_tools
from agents_remember.mcp.tools.core import server_info_payload
from agents_remember.models.core import ServingBuildPayload
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.models.tokens import count_response_tokens
from agents_remember.models.tools.tool_answer import bound_for
from agents_remember.serving import build_currentness as currentness
from agents_remember.serving import server_registry as registry
from agents_remember.serving.build_info import ServingBuild, runtime_source_digest

# What a server_info answer keeps in every way of serving, whatever its list leaves out.
ALWAYS_KEPT = (
    "ok",
    "configPath",
    "coordinationRoot",
    "workspaceRoot",
    "transcriptRoot",
    "servingBuild",
    "serving",
    "buildCurrentness",
    "runningServers",
    "toolServer",
    "agentBinding",
)
# The deepest worktree folder of this machine's AR work has 316 characters: paths as long are
# real, in the ordinary setting as in the scratch one.
DEEPEST_WORKTREE_CHARACTERS = 316


def _world(root: Path, monkeypatch: pytest.MonkeyPatch):
    package = root / "package"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("value = 'A'\n")
    build = ServingBuild(
        version="same",
        commit=None,
        booted_at="2026-11-05T00:00:00Z",
        source_digest=runtime_source_digest(package),
        package_root=str(package),
    )
    config = McpRuntimeConfig(
        config_path=root / "settings.json",
        coordination_root=root / "coordination",
        workspace_root=root,
        transcript_root=root / "logs",
    )
    monkeypatch.setattr(currentness, "_COMPARISONS", currentness._BuildComparisons())
    monkeypatch.setattr(currentness.build_info, "process_serving_build", lambda: build)
    monkeypatch.setattr(registry, "process_serving_build", lambda: build)
    monkeypatch.setattr(registry.atexit, "register", lambda _cleanup: None)
    return config, package, build


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    return _world(tmp_path, monkeypatch)


@pytest.fixture
def deep_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The world in a folder as deep as the deepest worktree, its log folder with it."""
    root = tmp_path
    while len(root.as_posix()) < DEEPEST_WORKTREE_CHARACTERS:
        root = root / "a-folder-as-deep-as-the-deepest-worktree"
    return _world(root / "world", monkeypatch)


def test_changed_python_is_stale_after_the_cache_expires_with_immutable_loaded_identity(
    world, monkeypatch
):
    config, package, build = world
    clock = [100.0]
    monkeypatch.setattr(currentness.time, "monotonic", lambda: clock[0])
    original = currentness.build_currentness(config)
    assert original is not None and original.state == "current"
    (package / "__init__.py").write_text("value = 'B'\n")
    clock[0] += 29
    assert currentness.build_currentness(config) == original
    clock[0] += 1
    stale = currentness.build_currentness(config)
    assert stale is not None and stale.state == "stale"
    assert stale.loadedDigest == build.source_digest
    assert stale.installedDigest == runtime_source_digest(package)
    assert stale.firstSeenAt and "reconnect" in (stale.remedy or "")
    clock[0] += 31
    repeated = currentness.build_currentness(config)
    assert repeated is not None
    assert repeated.firstSeenAt == stale.firstSeenAt
    assert build.source_digest == original.loadedDigest


def test_a_refreshed_reading_sees_a_change_inside_the_digest_cache_window(world):
    """A recovery path cannot wait out the 30-second cache while the files already differ.

    An ordinary call keeps answering from its cached reading, so the reading that must decide
    a mixed-version import failure asks for a fresh comparison and sees the change at once.
    """
    config, package, build = world
    current = currentness.build_currentness(config)
    assert current is not None and current.state == "current"
    (package / "__init__.py").write_text("value = 'B'\n")
    cached = currentness.build_currentness(config)
    assert cached is not None and cached.state == "current"
    refreshed = currentness.inspect_build(build, refresh=True)
    assert refreshed.state == "stale"
    assert refreshed.loadedDigest == build.source_digest
    assert refreshed.installedDigest == runtime_source_digest(package)
    # The fresh comparison replaces the cached reading rather than only bypassing it.
    repeated = currentness.build_currentness(config)
    assert repeated is not None and repeated.state == "stale"


def test_markdown_does_not_change_python_digest_but_python_addition_and_removal_do(world):
    config, package, build = world
    (package / "role.md").write_text("new operation\n")
    status = currentness.build_currentness(config)
    assert status is not None
    assert status.state == "current"
    added = package / "new.py"
    added.write_text("added = True\n")
    assert runtime_source_digest(package) != build.source_digest
    added.unlink()
    assert runtime_source_digest(package) == build.source_digest
    (package / "__init__.py").unlink()
    assert runtime_source_digest(package) is None


def test_checkout_is_compared_only_when_status_explicitly_requests_it(world, monkeypatch):
    config, _package, build = world
    checkout = config.workspace_root / "checkout"
    package = checkout / "mcp" / "src" / "agents_remember"
    package.mkdir(parents=True)
    (checkout / "mcp" / "pyproject.toml").touch()
    (checkout / ".git").mkdir()
    (package / "__init__.py").write_text("new = True\n")
    checkout_build = replace(build, package_root=str(package))
    monkeypatch.setattr(currentness.build_info, "process_serving_build", lambda: checkout_build)
    reads = []
    monkeypatch.setattr(
        currentness.build_info,
        "runtime_source_digest",
        lambda root: reads.append(root) or "sha256:different",
    )
    assert currentness.build_currentness(config) is None
    assert reads == []
    status = currentness.build_currentness(config, inspect_checkout=True)
    assert status is not None
    assert status.mode == "checkout" and status.state == "stale"
    assert len(reads) == 1
    assert currentness.build_currentness(config) is None
    assert len(reads) == 1


def test_unreadable_installed_or_unavailable_loaded_digest_is_unknown(world, monkeypatch):
    config, _package, build = world
    monkeypatch.setattr(currentness.build_info, "runtime_source_digest", lambda _root: None)
    unknown = currentness.build_currentness(config)
    assert unknown is not None
    assert unknown.state == "unknown" and unknown.reason and unknown.remedy is None
    missing = currentness.inspect_build(replace(build, source_digest=None))
    assert missing.state == "unknown" and missing.loadedDigest is None
    no_root = currentness.inspect_build(replace(build, package_root=None))
    assert no_root.reason is not None
    assert no_root.state == "unknown" and "root" in no_root.reason


def test_a_wheel_installed_under_a_checkout_is_still_an_installed_build(world):
    config, _package, build = world
    checkout = config.workspace_root / "checkout"
    source = checkout / "mcp" / "src" / "agents_remember"
    source.mkdir(parents=True)
    (checkout / "mcp" / "pyproject.toml").touch()
    (checkout / ".git").mkdir()
    installed = checkout / "venv" / "lib" / "site-packages" / "agents_remember"
    installed.mkdir(parents=True)
    (installed / "__init__.py").write_text("wheel = True\n")
    wheel = replace(build, package_root=str(installed))
    status = currentness.inspect_build(wheel)
    assert status.mode == "installed" and status.state == "stale"


def test_digest_cache_is_shared_between_status_and_inventory(world, monkeypatch):
    config, package, build = world
    reads = []
    monkeypatch.setattr(
        currentness.build_info,
        "runtime_source_digest",
        lambda root: reads.append(root) or build.source_digest,
    )
    cleanup = registry.register_server(config, "mcp")
    try:
        status = currentness.build_currentness(config)
        assert status is not None
        assert status.state == "current"
        assert registry.server_inventory(config)[0].currentness.state == "current"
        assert reads == [package]
    finally:
        cleanup()


def test_live_record_names_boot_settings_role_and_disappears_on_cleanup(world):
    config, _package, build = world
    cleanup = registry.register_server(config, "dashboard")
    path = config.coordination_root / "runtime" / "servers" / f"{os.getpid()}.json"
    assert path.is_file()
    servers = registry.server_inventory(config)
    assert len(servers) == 1
    server = servers[0]
    assert server.pid == os.getpid() and server.role == "dashboard"
    assert server.loadedDigest == build.source_digest and server.startedAt == build.booted_at
    assert server.configPath == str(config.config_path)
    cleanup()
    cleanup()
    assert not path.exists() and registry.server_inventory(config) == []


def test_inventory_identifies_stale_servers_and_role_specific_remedies(world, monkeypatch):
    config, package, _build = world
    cleanup = registry.register_server(config, "dashboard")
    (package / "__init__.py").write_text("new = True\n")
    try:
        server = registry.server_inventory(config)[0]
        assert server.currentness.state == "stale"
        assert server.currentness.loadedDigest != server.currentness.installedDigest
        assert server.currentness.remedy == "Restart the dashboard."
    finally:
        cleanup()
    # Nobody restarts a seat's server: its threads connect again. Every other tool server is
    # restarted, also one whose role this build does not know (a record of another build).
    seat = currentness.inspect_build(_build, role="mcp-seat").remedy
    assert seat is not None and seat.startswith(
        "Reconnect the tool server in this seat's threads, or reload the seat."
    )
    for role in ("mcp", "mcp-fallback", "a-role-of-a-later-build"):
        remedy = currentness.inspect_build(_build, role=role).remedy
        assert remedy == "Restart or reconnect this MCP server.", role


def _ways() -> tuple[serving_way.ServingWay, ...]:
    """The three ways of serving, each with its largest values."""
    longest_socket = place.socket_path(
        place.folder_candidates(2**32 - 1)[0], "seat", "/settings.json", "sha256:" + "0" * 64
    )
    return (
        serving_way.ServingWay(serving_way.OWN_SERVER),
        serving_way.ServingWay(serving_way.SEAT_SERVER, socket=longest_socket, sessions=lambda: 20),
        serving_way.ServingWay(
            serving_way.FALLBACK, reason="x y " * (serving_way.REASON_CHARACTERS // 4)
        ),
    )


@dataclass(frozen=True)
class _Inventory:
    """The records of the other running servers, beside the answering server's own."""

    directory: Path
    own: frozenset[str]
    config_path: str
    package_root: str
    loaded: str | None
    installed: str | None

    def write(self, records: int, every_stale: int) -> int:
        """Leave ``records`` records, every ``every_stale``-th other one stale; the stale count."""
        for path in self.directory.glob("*.json"):
            if path.name not in self.own:
                path.unlink()
        for number in range(records - len(self.own)):
            record = registry._ServerRecord(
                pid=records * 100 + number,
                role="mcp-seat",
                # A stale server runs the files as they were before the change.
                loadedDigest=self.loaded if number % every_stale == 0 else self.installed,
                startedAt=f"2026-11-05T01:{number:02d}:00Z",
                configPath=self.config_path,
                packageRoot=self.package_root,
                processStart=None,
            )
            (self.directory / f"{record.pid}.json").write_text(record.model_dump_json())
        assert len(list(self.directory.glob("*.json"))) == records
        return len(self.own) + len(range(0, records - len(self.own), every_stale))


def _assert_whole_list(whole: list[dict[str, Any]], records: int) -> None:
    """The whole result's list: every running server, the answering process among them."""
    assert len(whole) == records
    pids = {server["pid"] for server in whole}
    assert os.getpid() in pids
    # The earliest stale server, as a seat server of the files before a change, is listed too.
    assert records * 100 in pids


def _assert_bounded_answer(
    answer: dict[str, Any], config: McpRuntimeConfig, *, way: str, records: int, stale: int
) -> None:
    """The final mapping, its location attached: in its bound, structured, every server counted."""
    case = (records, way)
    assert "overflow" not in answer, case
    assert count_response_tokens(answer) <= bound_for("server_info"), case
    # The whole result is in the call's record in the log folder.
    log = Path(answer["log"])
    assert log.is_relative_to(config.transcript_root), case
    whole = json.loads(log.read_text(encoding="utf-8"))["runningServers"]
    _assert_whole_list(whole, records)
    # The answer counts every server by role and staleness and names the newest five.
    summary = answer["runningServers"]
    assert summary["count"] == records and summary["staleCount"] == stale, case
    assert summary["roles"] == {"mcp-seat": records}, case
    newest = sorted(whole, key=lambda server: (server["startedAt"], server["pid"]), reverse=True)
    assert [row["pid"] for row in summary["recent"]] == [row["pid"] for row in newest[:5]], case
    assert answer["serving"]["way"] == way and answer["serving"]["pid"] == os.getpid(), case
    assert [field for field in ALWAYS_KEPT if field not in answer] == [], case


def test_server_info_keeps_its_bound_in_each_way_of_serving_with_real_long_paths(
    deep_world, monkeypatch
):
    """Ten stale records, forty and sixty-eight, at paths as deep as the deepest worktree.

    Measured on the final mapping the caller gets, the record's location attached: in each
    way of serving the answer keeps its bound and every structured field, counts every
    server, and its record lists every server whole.
    """
    config, package, build = deep_world
    root = config.workspace_root.as_posix()
    assert len(root) >= DEEPEST_WORKTREE_CHARACTERS
    monkeypatch.setattr(registry, "_alive", lambda _record: True)
    monkeypatch.setattr(serving_way, "_declared", serving_way.ServingWay())
    # A role agent's tool server answers with the agent's binding too: the largest answer.
    binding = AgentBinding(
        agent_id=str(uuid.uuid4()),
        role="worker",
        request_id=str(uuid.uuid4()),
        report_path=f"{root}/role-reports/worker/report.md",
        master_ref=TaskDocumentRef(repository="agents-remember", path="a-master/task.json"),
        task_ref=TaskDocumentRef(repository="agents-remember", path="a-master/a-leaf.json"),
    )
    monkeypatch.setattr(core_tools, "read_agent_binding", lambda: binding)
    registry.register_server(config, "mcp-seat")
    loaded = build.source_digest
    (package / "__init__.py").write_text("new = True\n")
    directory = config.coordination_root / "runtime" / "servers"
    inventory = _Inventory(
        directory=directory,
        own=frozenset(path.name for path in directory.glob("*.json")),
        config_path=str(config.config_path),
        package_root=str(package),
        loaded=loaded,
        installed=runtime_source_digest(package),
    )
    serving_build = ServingBuildPayload(
        version="0",
        bootedAt=build.booted_at,
        sourceDigest=loaded,
        pythonExecutable=f"{root}/.venv/bin/python",
        packageRoot=str(package),
        commit="0" * 40,
    )
    # Ten records, all stale. Forty and sixty-eight, every second one stale.
    for records, every_stale in ((10, 1), (40, 2), (68, 2)):
        stale = inventory.write(records, every_stale)
        for way in _ways():
            serving_way.declare_serving_way(way)
            with tool_call_context("server_info", {}, config=config):
                answer = server_info_payload(config, serving_build)
            _assert_bounded_answer(answer, config, way=way.way, records=records, stale=stale)


def test_server_info_answer_counts_its_one_server_and_the_record_lists_it(world, monkeypatch):
    """Rule 9 in each of the three ways of serving.

    The process registers as the product's processes do, under the role of its way. The answer
    says how it serves, with the facts of that way, and counts it under that role; the call's
    record lists it.
    """
    config, _package, build = world
    monkeypatch.setattr(serving_way, "_declared", serving_way.ServingWay())
    roles = {
        serving_way.OWN_SERVER: "mcp",
        serving_way.SEAT_SERVER: "mcp-seat",
        serving_way.FALLBACK: "mcp-fallback",
    }
    facts = {
        serving_way.OWN_SERVER: set(),
        serving_way.SEAT_SERVER: {"socket", "sessions"},
        serving_way.FALLBACK: {"reason"},
    }
    for way in _ways():
        serving_way.declare_serving_way(way)
        cleanup = registry.register_server(config, serving_way.registry_role())
        try:
            with tool_call_context("server_info", {}, config=config):
                answer = server_info_payload(
                    config, ServingBuildPayload(version="0", bootedAt=build.booted_at)
                )
        finally:
            cleanup()
        role = roles[way.way]
        whole = json.loads(Path(answer["log"]).read_text(encoding="utf-8"))
        listed = [(server["pid"], server["role"]) for server in whole["runningServers"]]
        assert listed == [(os.getpid(), role)], way.way
        summary = answer["runningServers"]
        assert (summary["count"], summary["staleCount"], summary["roles"]) == (1, 0, {role: 1})
        assert [row["pid"] for row in summary["recent"]] == [os.getpid()], way.way
        serving = answer["serving"]
        assert (serving["way"], serving["pid"]) == (way.way, os.getpid())
        assert set(serving) - {"way", "pid"} == facts[way.way], way.way


def test_closed_server_lifetimes_release_their_atexit_callbacks(world, monkeypatch):
    config, _package, _build = world
    retained = []
    monkeypatch.setattr(registry.atexit, "register", retained.append)
    monkeypatch.setattr(
        registry.atexit,
        "unregister",
        lambda callback: retained.remove(callback) if callback in retained else None,
    )
    for _lifetime in range(16):
        cleanup = registry.register_server(config, "dashboard")
        assert retained == [cleanup]
        cleanup()
        cleanup()
        assert retained == []


def test_dead_or_reused_pid_records_are_removed_and_bad_records_do_not_hide_live_ones(world):
    config, _package, _build = world
    cleanup = registry.register_server(config, "mcp")
    directory = config.coordination_root / "runtime" / "servers"
    live = directory / f"{os.getpid()}.json"
    dead = json.loads(live.read_text())
    dead["pid"] = 2**30
    dead_path = directory / f"{dead['pid']}.json"
    dead_path.write_text(json.dumps(dead))
    reused = {**dead, "pid": os.getpid(), "processStart": "wrong-start"}
    reused_path = directory / "reused.json"
    reused_path.write_text(json.dumps(reused))
    (directory / "bad.json").write_text("not json")
    try:
        assert len(registry.server_inventory(config)) == 1
        assert not dead_path.exists() and not reused_path.exists()
        assert live.exists()
    finally:
        cleanup()


def test_registration_write_failures_are_logged_once_without_stopping_server(
    world, monkeypatch, caplog
):
    config, _package, _build = world
    monkeypatch.setattr(registry, "_WARNINGS", registry._RecordWarnings())

    def fail(_path, _text):
        raise OSError("read-only registry")

    monkeypatch.setattr(registry, "atomic_write_text", fail)
    first = registry.register_server(config, "mcp")
    second = registry.register_server(config, "mcp")
    assert caplog.text.count("could not be written") == 1
    first()
    second()


def test_cache_reclamation_tracks_live_boots_and_roots_at_two_population_sizes(world, monkeypatch):
    config, _package, build = world
    clock = [100.0]
    monkeypatch.setattr(currentness.time, "monotonic", lambda: clock[0])
    live = set()
    monkeypatch.setattr(registry, "_alive", lambda record: record.pid in live)
    directory = config.coordination_root / "runtime" / "servers"
    directory.mkdir(parents=True)
    for population in (4, 16):
        for number in range(population):
            package = config.workspace_root / f"server-{population}-{number}"
            package.mkdir()
            (package / "__init__.py").write_text("current = True\n")
            pid = population * 100 + number
            live.add(pid)
            record = registry._ServerRecord(
                pid=pid,
                role="mcp",
                loadedDigest="old-python-digest",
                startedAt=f"boot-{pid}",
                configPath=str(config.config_path),
                packageRoot=str(package),
                processStart=None,
            )
            (directory / f"{pid}.json").write_text(record.model_dump_json())
        assert len(registry.server_inventory(config)) == population
        assert len(currentness._COMPARISONS._first_seen) == population
        replacement_path = directory / f"{population * 100}.json"
        replaced = json.loads(replacement_path.read_text())
        old_boot = replaced["startedAt"]
        replaced["startedAt"] = f"replacement-{population}"
        replacement_path.write_text(json.dumps(replaced))
        assert len(registry.server_inventory(config)) == population
        assert len(currentness._COMPARISONS._first_seen) == population
        assert old_boot not in {identity[2] for identity in currentness._COMPARISONS._first_seen}
        live.clear()
        # Observation times belong to live boot identities, not indefinitely to a root.
        assert registry.server_inventory(config) == []
        assert currentness._COMPARISONS._first_seen == {}
        assert len(currentness._COMPARISONS._digests) == population
        clock[0] += currentness.DIGEST_CACHE_SECONDS
        assert registry.server_inventory(config) == []
        assert currentness._COMPARISONS._digests == {}
    # The observing process remains retained even if it has no registered server record.
    currentness.inspect_build(replace(build, source_digest="old-observer"))
    own = currentness.inspect_build(build)
    registry.server_inventory(config)
    assert own.state == "current"
    assert list(currentness._COMPARISONS._digests) == [build.package_root]
    assert currentness._COMPARISONS._first_seen == {}
