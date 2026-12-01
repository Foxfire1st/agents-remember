"""The ``paseoRuntime`` block a cold host needs before it can dispatch a start.

A cold first run has to write the block the installer writes, and the block names the runtime's
own address: the build-pinned install prefix, the daemon home, the listen address and the dashboard
origins. Those names live in this layer, beside the provisioning commands that write them, so the
settings writer asks for a fresh block instead of spelling an address of its own.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from agents_remember.errors import NodeRuntimeFailure, PaseoRuntimeFailure
from agents_remember.kernel.primitives.paseo_node_paths import xdg_home
from agents_remember.kernel.primitives.paseo_runtime_settings import (
    DASHBOARD_ORIGINS,
    DEFAULT_HOST_LISTEN,
)

#: The directory names of the provisioned runtime under the XDG data and state homes.
RUNTIME_DIRECTORY = "paseo"

#: Harnesses the host runs over ACP and does not name as a built-in provider. The command is the
#: one the host starts; an absent command gets no entry.
_ACP_HARNESSES: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    ("hermes", "hermes", ("hermes", "acp"), "Hermes"),
)


def _installed_providers() -> dict[str, Any]:
    """The provider entries a cold host can run from the ACP commands installed on this machine."""

    providers: dict[str, Any] = {}
    for harness_id, command, argv, label in _ACP_HARNESSES:
        if shutil.which(command) is None:
            continue
        providers[harness_id] = {
            "extends": "acp",
            "command": list(argv),
            "label": label,
        }
    return providers


def fresh_host_block(port: int) -> dict[str, Any]:
    """The complete ``paseoRuntime`` block of a fresh installation (the installed setup procedure's step 3)."""

    try:
        data = xdg_home("XDG_DATA_HOME", Path.home() / ".local/share")
        state = xdg_home("XDG_STATE_HOME", Path.home() / ".local/state")
    except NodeRuntimeFailure as error:
        raise PaseoRuntimeFailure.from_node(error) from error
    return {
        "installPrefix": (data / "agents-remember" / RUNTIME_DIRECTORY / "prefix").as_posix(),
        "home": (state / "agents-remember" / RUNTIME_DIRECTORY).as_posix(),
        "listen": DEFAULT_HOST_LISTEN,
        "providers": _installed_providers(),
        "embed": [
            {
                "dashboardOrigin": origin.format(port=port),
                "frameBaseUrl": f"http://{DEFAULT_HOST_LISTEN}",
            }
            for origin in DASHBOARD_ORIGINS
        ],
    }
