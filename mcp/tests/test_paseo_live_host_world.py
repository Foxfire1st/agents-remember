"""The live-host world's confinement, checked without a host.

The live lane cannot show what the world keeps out, nor what happens when its stop fails, so these
cases check `paseo_live_host` directly: the environment it hands the host and actor, and the
reclamation of processes that outlive a failed stop.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import conftest
import paseo_live_host
import pytest
from paseo_live_host import (
    OPT_IN,
    LiveWorldError,
    open_world,
    processes_naming,
    require_live_opt_in,
    stop_world,
)

_CREDENTIALS_THE_SUFFIX_RULE_MISSES = (
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
    "CLAUDE_CODE_SESSIONS_OAUTH_TOKEN",
    "CLAUDE_BRIDGE_OAUTH_TOKEN",
    "CLAUDE_TRUSTED_DEVICE_TOKEN",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_CLIENT_KEY",
    "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE",
    "CLAUDE_CODE_ARTIFACTS_API_TOKEN",
    "CLAUDE_CODE_MEMORY_API_TOKEN",
    "CLAUDE_CODE_HFI_BEARER_TOKEN",
    "CLAUDE_CODE_SLACK_TAG_TOKEN",
    "ANTHROPIC_IDENTITY_TOKEN",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GITHUB_ENTERPRISE_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "MCP_CLIENT_SECRET",
    "MCP_XAA_IDP_CLIENT_SECRET",
)


class _Options:
    def __init__(self, live: bool) -> None:
        self.live = live

    def getoption(self, name: str) -> bool:
        assert name == OPT_IN
        return self.live


def test_an_exported_opt_in_variable_neither_survives_the_run_nor_opts_the_lane_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inherited = {"AR_LIVE_PASEO_HOST": "1", "PATH": "/usr/bin"}
    conftest._strip_inherited_service_inputs(inherited)
    assert inherited == {"PATH": "/usr/bin"}
    # Harness credentials whose names the suffix rule misses are stripped by name, each of them.
    credentials = {name: "runner-value" for name in _CREDENTIALS_THE_SUFFIX_RULE_MISSES}
    credentials["PATH"] = "/usr/bin"
    conftest._strip_inherited_service_inputs(credentials)
    assert credentials == {"PATH": "/usr/bin"}
    # Even a variable set after the strip opts nothing in: only the command-line option does.
    monkeypatch.setenv("AR_LIVE_PASEO_HOST", "1")
    with pytest.raises(pytest.skip.Exception, match=OPT_IN):
        require_live_opt_in(_Options(live=False))
    require_live_opt_in(_Options(live=True))


def test_the_world_keeps_no_session_login_or_selector_of_the_process_that_runs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    near_misses = {
        "CLAUDE_CODE_MESSAGING_SOCKET": "/run/runner/socket",
        "CLAUDE_CODE_MESSAGING_TOKEN": "runner-token",
        "CLAUDE_CODE_SESSION_ID": "runner-session",
        "CLAUDE_CONFIG_DIR": "/home/runner/.claude-other",
        "CLAUDECODE": "1",
        "ANTHROPIC_API_KEY": "runner-key",
        "ANTHROPIC_BASE_URL": "https://example.invalid",
        "PASEO_HOME": "/home/runner/.paseo",
        "AR_COORDINATION_ROOT": "/home/runner/coordination",
        "CODEX_HOME": "/home/runner/.codex",
        "SSH_AUTH_SOCK": "/run/runner/agent",
    }
    for name, value in near_misses.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    world = open_world(tmp_path / "world")
    kept = set(world.environment)
    assert kept.isdisjoint(near_misses)
    assert not any(name.startswith(("CLAUDE", "ANTHROPIC_")) for name in kept)
    assert world.environment["PATH"] == paseo_live_host.os.environ["PATH"]
    assert world.environment["LC_ALL"] == "C.UTF-8"
    assert world.environment["HOME"] == str(world.user_home)
    for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "TMPDIR"):
        assert Path(world.environment[name]).is_relative_to(world.root)
    assert world.port not in {6767, 6820, 9785, 9786, 9797}


def test_a_failed_stop_still_ends_and_names_every_process_left_in_the_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = open_world(tmp_path / "world")

    def failing_stop(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise LiveWorldError("paseo stop failed; see receipts")

    monkeypatch.setattr(paseo_live_host, "run_host_command", failing_stop)
    left = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], cwd=world.root)
    try:
        with pytest.raises(LiveWorldError) as failure:
            stop_world(world)
        assert left.wait(timeout=30) is not None
        assert f"'pid': {left.pid}" in str(failure.value)
        assert "paseo stop failed" in str(failure.value)
        assert processes_naming(world.root) == []
        assert not world.credential.exists()
    finally:
        if left.poll() is None:
            left.kill()
            left.wait()


def test_a_failed_credential_removal_still_ends_and_names_every_process_left_in_the_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = open_world(tmp_path / "world")

    def stopped(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {"ok": True}

    def failing_removal(_world: object) -> None:
        raise PermissionError("the credential copy could not be unlinked")

    monkeypatch.setattr(paseo_live_host, "run_host_command", stopped)
    monkeypatch.setattr(paseo_live_host, "remove_claude_credential", failing_removal)
    left = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], cwd=world.root)
    try:
        with pytest.raises(LiveWorldError) as failure:
            stop_world(world)
        assert left.wait(timeout=30) is not None
        assert f"'pid': {left.pid}" in str(failure.value)
        assert "credential removal failure" in str(failure.value)
        assert "could not be unlinked" in str(failure.value)
        assert processes_naming(world.root) == []
    finally:
        if left.poll() is None:
            left.kill()
            left.wait()
