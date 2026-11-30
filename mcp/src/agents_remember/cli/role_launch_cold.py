"""The launcher's cold Bootstrap provision.

On a machine where the host does not run yet, the launcher has no catalog to read. Bootstrap's
first launcher view therefore runs the same first-run provision the cold start runs: the scaffold,
the runtime block once, and the host. The real host catalog is read after that, so every choice —
harness, model, effort and mode — is the host's own. This module names that one step for the
launcher; it owns no catalog of its own.
"""

from __future__ import annotations

import time
from typing import Any

from agents_remember.cli import role_launch_first_run
from agents_remember.errors import RolePreparationError
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig


def provision_bootstrap_host(config: McpRuntimeConfig) -> dict[str, Any]:
    """Run the cold first-run provision and answer with the report of its stages."""

    try:
        return role_launch_first_run.prepare_first_run(config)
    except RolePreparationError as error:
        # The supervisor can answer a moment after it first listens. A start that is still
        # settling is retried once; every other failure is the state the caller must see.
        if "daemon_not_answering" not in error.detail:
            raise
        time.sleep(3)
        return role_launch_first_run.prepare_first_run(config)


def cold_start_detail(report: dict[str, Any]) -> str:
    """Say which one step this launcher view ran before the host's choices were read."""

    stages = report.get("stages") if isinstance(report, dict) else None
    host = next(
        (
            stage
            for stage in stages or []
            if isinstance(stage, dict) and stage.get("stage") == "host"
        ),
        None,
    )
    if isinstance(host, dict) and host.get("state") == "provisioned":
        return (
            "The host was not installed or not running, so this launcher view installed and "
            "started it. Choose the harness, model, effort and mode the host offers."
        )
    return (
        "The host was not installed or not running, so this launcher view prepared it. "
        "Choose the harness, model, effort and mode the host offers."
    )
