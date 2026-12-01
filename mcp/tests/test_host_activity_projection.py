"""Startup reconciliation and notification-only host activity intake (MIK-R167)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from agents_remember.cli import dashboard, paseo_role_registry
from agents_remember.cli.paseo_bridge import PaseoBridgeFailure
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import host_port
from agents_remember.serving import change_watcher as watcher
from agents_remember.serving.change_watcher import ChangePacer
from agents_remember.serving.paseo.paseo_plugin_files import publish_role_agent
from agents_remember.serving.projections import host_activity
from agents_remember.serving.projections.projection_inputs import (
    ProjectionInputState,
    ProjectionReaders,
    ProjectionRefresh,
    RefreshPass,
)
from agents_remember.serving.projector import Projector
from test_paseo_role_agents import runtime_config

NOW = datetime(2026, 10, 15, tzinfo=UTC)


def test_supervisor_lease_heartbeat_is_not_a_host_activity_input(
    tmp_path: Path,
) -> None:
    home = tmp_path / "host"
    config = runtime_config(tmp_path, home)
    publish(home)
    publication = home / "agents-remember" / host_activity.HOST_ACTIVITY_FILE
    record = home / "paseo.pid"
    record.write_text('{"pid": 123, "heartbeat": true}')
    location = host_port().activity_directory
    roots = watcher.projection_watch_plan(config, location).roots
    assert home / "agents-remember" in roots
    assert record not in roots
    assert not any(
        root == home or root in home.parents
        for root in roots
        if root not in watcher.projection_watch_plan(config, location).shallow
    )
    assert watcher.projection_domains_for_paths(config, {str(publication)}, location) == frozenset(
        {watcher.ProjectionDomain.HOST_ACTIVITY}
    )


def test_dashboard_composition_binds_the_existing_bridge(tmp_path: Path) -> None:
    home = tmp_path / "host"
    config = runtime_config(tmp_path, home)
    publish(home, "current")
    snapshot = {"serverId": "host", "publication": {"bootId": "current"}}
    with patch.object(
        paseo_role_registry,
        "bridge_call",
        side_effect=[{"serverId": "host", "complete": True, "agents": []}, snapshot],
    ) as bridge:
        collaborators = dashboard.serving_collaborators(config)
        assert collaborators.host_activity_reconcile is not None
        answer = collaborators.host_activity_reconcile(config)
        assert answer["publication"] == snapshot["publication"]
        assert answer["registryRecovery"]["unjudgedAgents"] == 0
        assert bridge.call_args_list == [
            call(config, "role-registry", {}),
            call(config, "host-activity-snapshot", {}),
        ]
        assert collaborators.review_trees_shutdown is not None
        collaborators.review_trees_shutdown()


def publish(home: Path, boot: str = "boot-a", **agents: object) -> None:
    directory = home / "agents-remember"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / host_activity.HOST_ACTIVITY_FILE).write_text(
        json.dumps({"bootId": boot, "complete": True, "agents": agents, "ignoredEvents": 3}),
        encoding="utf-8",
    )


def test_unstamped_turn_ends_trigger_delivery_once_per_plugin_boot(tmp_path: Path) -> None:
    home = tmp_path / "host"
    config = runtime_config(tmp_path, home)
    agents = {
        "closed": {"state": "closed"},
        "ended": {"state": "ended"},
        "idle": {"state": "idle"},
        "running": {"state": "in-turn"},
    }
    publish(home, "boot-a", **agents)
    assert publish_role_agent(
        home,
        "idle",
        {"role": "worker", "task": "repo/master/leaf.json", "reportPath": "/report"},
    )
    path = home / "agents-remember" / host_activity.HOST_ACTIVITY_FILE
    original = path.read_bytes()
    delivery_seen: dict[str, str] = {}
    usage_seen: dict[str, str] = {}
    assert host_activity.turn_ended_agents(config, delivery_seen) == ["closed", "ended", "idle"]
    assert host_activity.turn_ended_agents(config, delivery_seen) == []
    assert delivery_seen == dict.fromkeys(("closed", "ended", "idle"), "unstamped:boot-a")
    assert host_activity.new_stamped_ends(config, usage_seen) == []
    assert path.read_bytes() == original

    publish(home, "boot-a", **{**agents, "idle": {"state": "idle", "eventAt": NOW.isoformat()}})
    assert host_activity.turn_ended_agents(config, delivery_seen) == ["idle"]
    assert host_activity.new_stamped_ends(config, usage_seen) == ["idle"]
    assert host_activity.turn_ended_agents(config, delivery_seen) == []
    assert host_activity.new_stamped_ends(config, usage_seen) == []

    publish(home, "boot-b", **agents)
    assert host_activity.turn_ended_agents(config, delivery_seen) == ["closed", "ended", "idle"]
    assert host_activity.turn_ended_agents(config, delivery_seen) == []
    assert delivery_seen == dict.fromkeys(("closed", "ended", "idle"), "unstamped:boot-b")
    assert host_activity.new_stamped_ends(config, usage_seen) == []


def test_startup_replaces_old_activity_before_it_can_be_served(tmp_path: Path) -> None:
    home = tmp_path / "host"
    config = runtime_config(tmp_path, home)
    publish(home, known={"state": "in-turn", "eventAt": "2026-10-14T00:00:00Z"})
    publish_role_agent(
        home,
        "known",
        {"role": "worker", "task": "repo/master/leaf.json", "reportPath": "/report"},
    )

    def reconcile(*_args: object) -> dict[str, object]:
        publish(home, known={"state": "idle"}, stranger={"state": "in-turn"})
        return {"publication": {"bootId": "boot-a"}}

    intake = host_activity.HostActivityInput(supervisor_armed=lambda: True)
    with patch.object(intake, "_reconcile", side_effect=reconcile) as bridge:
        snapshot = intake.read(config)
        assert snapshot.known
        assert [
            (row.task_key, row.activity.state, row.activity.eventAt) for row in snapshot.agents
        ] == [("repo/master/leaf.json", "idle", None)]
        assert snapshot.ignored_agents == 4
        publish(home, known={"state": "permission", "eventAt": NOW.isoformat()})
        changed = intake.read(config)
        assert changed.agents[0].activity.state == "permission"
        bridge.assert_called_once_with(config)


def test_a_new_host_boot_and_a_new_dashboard_each_require_the_whole_read(
    tmp_path: Path,
) -> None:
    home = tmp_path / "host"
    config = runtime_config(tmp_path, home)
    publish(home)
    intake = host_activity.HostActivityInput(supervisor_armed=lambda: True)
    with patch.object(
        intake, "_reconcile", return_value={"publication": {"bootId": "boot-a"}}
    ) as bridge:
        assert intake.read(config).known
        publish(home, "boot-b")
        assert not intake.read(config).known  # stale acknowledgement cannot certify this boot
        assert bridge.call_count == 2
        assert not intake.read(config).known
        assert bridge.call_count == 2
    bridge = Mock(side_effect=PaseoBridgeFailure("offline", "host unavailable"))
    assert not host_activity.HostActivityInput(bridge, lambda: True).read(config).known
    bridge.assert_called_once()


def test_an_older_reconciliation_answer_cannot_certify_a_boot(tmp_path: Path) -> None:
    home = tmp_path / "host"
    config = runtime_config(tmp_path, home)
    publish(home, "boot-a")
    intake = host_activity.HostActivityInput(supervisor_armed=lambda: True)

    def late_reply(_config: McpRuntimeConfig) -> dict[str, object]:
        # The next read sees a fresh generation in this boot before the older request answers.
        publish(home, "boot-a", known={"state": "idle"})
        with patch.object(
            intake, "_reconcile", return_value={"publication": {"bootId": "boot-a", "reconcile": 5}}
        ):
            assert intake.read(config).known
        return {"publication": {"bootId": "boot-a", "reconcile": 4}}

    with patch.object(intake, "_reconcile", side_effect=late_reply):
        assert intake.read(config).known
    assert intake._reconciled_reply == ("boot-a", 5)


def test_idle_heartbeats_do_not_read_activity_or_launch_another_snapshot(
    tmp_path: Path,
) -> None:
    home = tmp_path / "host"
    config = runtime_config(tmp_path, home)
    publish(home)
    bridge = Mock(return_value={"publication": {"bootId": "boot-a"}})
    state = ProjectionInputState(host_activity=host_port().activity_reader(bridge, lambda: True))
    readers = ProjectionReaders(repo_surfaces=lambda _config, _now: ([], []))
    observer = config.coordination_root / "logs" / "observer"
    state.read(
        config,
        readers,
        observer_root=observer,
        pass_=RefreshPass(NOW, ProjectionRefresh.full()),
    )
    with patch.object(
        host_activity,
        "_read_publication",
        side_effect=AssertionError("periodic activity read"),
    ):
        for seconds in range(15, 301, 15):
            inputs = state.read(
                config,
                readers,
                observer_root=observer,
                pass_=RefreshPass(NOW + timedelta(seconds=seconds), ProjectionRefresh.heartbeat()),
            )
            assert inputs.host_activity.known
    bridge.assert_called_once()


def test_periodic_full_and_degraded_wakes_retain_host_without_reads(
    tmp_path: Path,
) -> None:
    config = runtime_config(tmp_path, tmp_path / "host")
    publish(tmp_path / "host")
    state = ProjectionInputState(
        host_activity=host_port().activity_reader(
            Mock(return_value={"publication": {"bootId": "boot-a"}}), lambda: True
        ),
    )
    readers = ProjectionReaders(repo_surfaces=lambda _config, _now: ([], []))
    observer = config.coordination_root / "logs" / "observer"
    state.read(
        config,
        readers,
        observer_root=observer,
        pass_=RefreshPass(NOW, ProjectionRefresh.full()),
    )

    async def exercise():
        clock = [0.0]
        with patch.object(watcher, "time", SimpleNamespace(monotonic=lambda: clock[0])):
            pacer = ChangePacer(interval=1)
            pacer.set_watcher_healthy(True)
            clock[0] = 301
            heal = await pacer.wait()
            assert heal.reason == "full"
            projector = Projector(config)
            for wake in (heal,):
                inputs = state.read(
                    config,
                    readers,
                    observer_root=observer,
                    pass_=RefreshPass(NOW, projector._next_refresh(wake)),
                )
                assert inputs.host_activity.known
            pacer.acknowledge(heal)
            pacer.confirm_full_published()
            pacer.set_watcher_healthy(False)
            clock[0] += 2
            degraded = await pacer.wait()
            assert degraded.reason == "interval"
            inputs = state.read(
                config,
                readers,
                observer_root=observer,
                pass_=RefreshPass(NOW, projector._next_refresh(degraded)),
            )
            assert inputs.host_activity.known

    with (
        patch.object(
            host_activity,
            "_read_publication",
            side_effect=AssertionError("periodic host read"),
        ),
        patch.object(
            host_activity,
            "read_role_agents",
            side_effect=AssertionError("periodic role-record read"),
        ),
    ):
        asyncio.run(exercise())


def test_failed_boot_reconcile_retries_only_after_a_new_publication(
    tmp_path: Path,
) -> None:
    home = tmp_path / "host"
    config = runtime_config(tmp_path, home)
    publish(home)
    bridge = Mock(
        side_effect=[
            PaseoBridgeFailure("offline", "host unavailable"),
            {"publication": {"bootId": "boot-a"}},
        ]
    )
    intake = host_activity.HostActivityInput(bridge, lambda: True)
    assert not intake.read(config).known
    assert not intake.read(config).known
    assert bridge.call_count == 1
    publish(home, known={"state": "idle"})
    assert intake.read(config).known
    assert bridge.call_count == 2
