from __future__ import annotations

import copy
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agents_remember.cli import (
    paseo_catalog_reader,
    role_launch_preparation,
    role_launch_routes,
)
from agents_remember.cli.paseo_bridge import PaseoBridgeFailure
from agents_remember.cli.paseo_catalog import (
    LaunchSelectionRefused,
    launcher_options,
    resolve_agent_selection,
)
from agents_remember.kernel.primitives.paseo_host_contract import PASEO_VERSION
from agents_remember.kernel.primitives.paseo_runtime_settings import parse_paseo_runtime_settings
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.role_launcher import (
    RoleAgentOverride,
    RoleLauncherOptionsRequest,
)
from fastapi import HTTPException
from paseo_runtime_test_support import write_runtime_block


def _requested_launch_values(*args, **kwargs):
    # These preserved tests assert the original three choices; R71 tests below assert the
    # new full options, mode, feature and provenance contract independently.
    agent_id, options = resolve_agent_selection(*args, **kwargs)
    return agent_id, {
        key: value for key, value in options.items() if key in {"model", "effort", "serviceTier"}
    }


def _legacy_options_fields(*args, **kwargs):
    return _legacy_options_projection(launcher_options(*args, **kwargs))


def _legacy_options_projection(reply):
    reply = copy.deepcopy(reply)
    reply["roleDefaults"] = {
        key: value
        for key, value in reply["roleDefaults"].items()
        if key in {"agent", "model", "effort", "serviceTier", "available"}
    }
    reply.pop("catalogDiscovery", None)
    for agent in reply["agents"]:
        for key in ("discovery", "modelsKnown", "acceptsToolServers"):
            agent.pop(key, None)
        for key in ("modes", "modesKnown", "defaultModeId", "fetchedAt"):
            agent.pop(key, None)
        for model in agent["models"]:
            model.pop("features", None)
            model.pop("discovery", None)
    return reply


HARNESS_ORDER = ("claude", "codex", "pi", "eve")
CATALOG: dict[str, Any] = {
    "runtime": {"serverId": "srv_configured", "version": PASEO_VERSION},
    "providers": [
        {
            "id": "codex",
            "label": "Codex",
            "modes": [],
            "models": [
                {
                    "id": "gpt-a",
                    "label": "GPT A",
                    "description": "first",
                    "isDefault": True,
                    "efforts": [{"id": "low", "label": "Low"}, {"id": "high", "label": "High"}],
                    "defaultEffort": "low",
                    "serviceTiers": [],
                },
                {"id": "gpt-b", "label": "GPT B", "efforts": [], "serviceTiers": []},
            ],
        },
        {"id": "eve", "label": "Eve", "models": [], "modes": []},
        {"id": "pi", "label": "Pi", "models": [], "listingError": "auth missing"},
    ],
}


def runtime_config(
    root: Path, *, listen: str | None = "127.0.0.1:6833", **overrides: str
) -> McpRuntimeConfig:
    settings = (
        parse_paseo_runtime_settings(
            {
                "installPrefix": (root / "prefix").as_posix(),
                "home": (root / "home").as_posix(),
                "listen": listen,
                "version": PASEO_VERSION,
                "providers": {},
                "embed": [],
                **overrides,
            }
        )
        if listen
        else None
    )
    write_runtime_block(root / "settings" / "mcp.json", settings)
    return McpRuntimeConfig(
        config_path=root / "settings" / "mcp.json",
        coordination_root=root / "coordination",
        workspace_root=root / "projects",
        transcript_root=root / "coordination" / "logs" / "mcp",
    )


def defaults(
    agent: str | None = "codex", model: str | None = None, effort: str | None = None
) -> dict[str, str | None]:
    return {"agent": agent, "model": model, "effort": effort, "serviceTier": None}


class FakeBridge:
    """Stands in for ``bridge_call``: answers from a queue and records every call."""

    def __init__(self, *answers: dict[str, Any] | PaseoBridgeFailure) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(
        self, _config: McpRuntimeConfig, command: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        self.calls.append((command, payload))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, PaseoBridgeFailure):
            raise answer
        return copy.deepcopy(answer)


class PaseoCatalogTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = runtime_config(self.root)
        self.config.workspace_root.mkdir()
        self.config.coordination_root.mkdir(exist_ok=True)

    def bridge(self, *answers: dict[str, Any] | PaseoBridgeFailure) -> FakeBridge:
        fake = FakeBridge(*(answers or (CATALOG,)))
        patcher = patch.object(paseo_catalog_reader, "bridge_call", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def options(
        self,
        role_defaults: dict[str, str | None],
        *,
        config: McpRuntimeConfig | None = None,
        **request: Any,
    ) -> dict[str, Any]:
        """One call of the options route, with task resolution and settings stubbed out."""

        request.setdefault("role", "architect")
        with (
            patch.object(
                role_launch_routes,
                "resolve_role_launch_context",
                return_value=SimpleNamespace(role=request["role"]),
            ),
            patch.object(
                role_launch_preparation,
                "_role_defaults",
                return_value=(dict(role_defaults), HARNESS_ORDER),
            ),
            patch.object(
                role_launch_routes, "_receipt_path", return_value=self.root / "receipt.json"
            ),
            patch.object(role_launch_routes, "_read_receipt", return_value=None),
        ):
            response = role_launch_routes._role_launch_options_endpoint(
                config or self.config, RoleLauncherOptionsRequest(**request)
            )
        return _legacy_options_projection(json.loads(bytes(response.body)))


class LauncherOptionsTests(PaseoCatalogTestCase):
    def test_options_come_from_the_runtime_catalog(self) -> None:
        bridge = self.bridge()
        taskless = self.options(defaults("codex", "gpt-a", "high"))
        bound = self.options(defaults("codex", "gpt-a", "high"), role="manager")

        self.assertEqual(set(taskless), {"roleDefaults", "agents", "catalogOrigin", "executions"})
        self.assertEqual(set(bound), {"roleDefaults", "agents", "catalogOrigin", "execution"})
        self.assertEqual(taskless["executions"], [])
        self.assertIsNone(bound["execution"])
        self.assertEqual(
            taskless["roleDefaults"],
            {
                "agent": "codex",
                "model": "gpt-a",
                "effort": "high",
                "serviceTier": None,
                "available": True,
            },
        )
        self.assertRegex(taskless["catalogOrigin"], r"^paseo:[0-9a-f]{32}$")
        self.assertEqual(
            taskless["agents"],
            [{k: v for k, v in row.items() if k != "modes"} for row in CATALOG["providers"]],
        )
        model_less, failed = taskless["agents"][1], taskless["agents"][2]
        self.assertEqual(model_less, {"id": "eve", "label": "Eve", "models": []})
        self.assertEqual(failed["listingError"], "auth missing")
        self.assertEqual(
            bridge.calls,
            [("catalog", {"cwd": self.config.workspace_root.as_posix(), "mode": "metadata"})] * 2,
        )

    def test_selected_options_reads_only_the_requested_pair(self) -> None:
        role_reads = self.bridge()
        offer = {
            "id": "service_tier",
            "type": "select",
            "options": [{"id": "priority", "label": "Fast"}],
        }
        selected_read = FakeBridge(
            {
                "readAt": "2026-10-26T16:00:00+00:00",
                "selectedFeatures": {
                    "provider": "codex",
                    "model": "gpt-b",
                    "features": [offer],
                    "serviceTiers": offer["options"],
                },
            }
        )
        request = RoleLauncherOptionsRequest(role="architect", agentId="codex", modelId="gpt-b")
        with (
            patch.object(
                role_launch_routes,
                "resolve_role_launch_context",
                return_value=SimpleNamespace(role="architect"),
            ),
            patch.object(paseo_catalog_reader, "bridge_call", selected_read),
        ):
            answer = role_launch_routes._role_launch_options_endpoint(self.config, request)
        selected = json.loads(bytes(answer.body))["modelOptions"]
        self.assertEqual((selected["agentId"], selected["modelId"]), ("codex", "gpt-b"))
        self.assertEqual(selected["features"], [{**offer, "permissionBearing": False}])
        self.assertEqual(role_reads.calls, [])
        self.assertEqual(
            selected_read.calls,
            [
                (
                    "catalog",
                    {
                        "cwd": self.config.workspace_root.as_posix(),
                        "mode": "selected",
                        "selectedProvider": "codex",
                        "selectedModel": "gpt-b",
                    },
                )
            ],
        )

    def test_each_view_and_start_asks_fresh_and_refresh_rescans(self) -> None:
        bridge = self.bridge()
        first = self.options(defaults())
        second = self.options(defaults())
        self.assertEqual(len(bridge.calls), 2)
        self.assertNotEqual(first["catalogOrigin"], second["catalogOrigin"])
        _requested_launch_values(self.config, defaults(), HARNESS_ORDER, None)
        self.assertEqual(len(bridge.calls), 4)
        self.assertEqual(
            [payload["mode"] for _, payload in bridge.calls[-2:]], ["metadata", "selected"]
        )
        self.options(defaults(), refreshCatalog=True)
        self.assertTrue(bridge.calls[-1][1]["refresh"])

    def test_an_unoffered_default_is_flagged_and_never_replaced(self) -> None:
        self.bridge()
        cases: dict[str, tuple[dict[str, str | None], bool]] = {
            "agent, model and effort offered": (defaults("codex", "gpt-a", "high"), True),
            "agent only": (defaults("codex"), True),
            "model-less provider": (defaults("eve"), True),
            "provider whose listing failed": (defaults("pi"), True),
            "agent not offered": (defaults("claude", "opus"), False),
            "model not offered": (defaults("codex", "gpt-z"), False),
            "effort not offered": (defaults("codex", "gpt-a", "max"), False),
            "model has no efforts": (defaults("codex", "gpt-b", "low"), False),
            "effort without a model": (defaults("codex", None, "low"), False),
            "model on a model-less provider": (defaults("eve", "eve-1"), False),
        }
        for label, (configured, available) in cases.items():
            with self.subTest(label):
                self.assertEqual(
                    self.options(configured)["roleDefaults"],
                    {**configured, "available": available},
                )
        with self.subTest("no agent configured: the first harness the catalog offers"):
            detected = _legacy_options_fields(self.config, defaults(None), HARNESS_ORDER)
            self.assertEqual(
                detected["roleDefaults"],
                {
                    "agent": "codex",
                    "model": None,
                    "effort": None,
                    "serviceTier": None,
                    "available": True,
                },
            )
        with self.subTest("no agent configured and none of the harnesses offered"):
            nothing = _legacy_options_fields(self.config, defaults(None), ("claude",))
            self.assertEqual(
                nothing["roleDefaults"],
                {
                    "agent": None,
                    "model": None,
                    "effort": None,
                    "serviceTier": None,
                    "available": False,
                },
            )

    def test_whole_failure_uses_previous_success_without_erasing_it(self) -> None:
        bridge = self.bridge(CATALOG, PaseoBridgeFailure("paseo_daemon_unreachable", "unreachable"))
        first = self.options(defaults())
        second = self.options(defaults())
        self.assertEqual(first["agents"][:2], second["agents"][:2])
        self.assertEqual(first["agents"][2]["models"], second["agents"][2]["models"])
        self.assertEqual(len(bridge.calls), 2)

    def test_an_unreadable_catalog_leaves_configured_choices_unchecked(self) -> None:
        self.bridge({})
        result = _legacy_options_fields(
            self.config, defaults("codex", "gpt-a", "high"), HARNESS_ORDER
        )
        self.assertTrue(result["roleDefaults"]["available"])

    def test_not_configured_runtime_still_names_the_missing_authority(self) -> None:
        bridge = self.bridge()
        unconfigured = runtime_config(self.root / "unconfigured", listen=None)
        with self.assertRaises(HTTPException) as raised:
            self.options(defaults(), config=unconfigured)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(bridge.calls, [])


class LaunchValidationTests(PaseoCatalogTestCase):
    def test_a_launch_is_validated_against_the_catalog_before_anything_is_created(self) -> None:
        self.bridge()
        role = defaults("codex", "gpt-a", "high")
        accepted: dict[str, tuple[RoleAgentOverride | None, tuple[str, dict[str, str]]]] = {
            "role defaults": (None, ("codex", {"model": "gpt-a", "effort": "high"})),
            "model override drops the role effort": (
                RoleAgentOverride(agentId="codex", modelId="gpt-b"),
                ("codex", {"model": "gpt-b"}),
            ),
            "effort override on the role model": (
                RoleAgentOverride(agentId="codex", effortId="low"),
                ("codex", {"model": "gpt-a", "effort": "low"}),
            ),
            "another agent drops the role model and effort": (
                RoleAgentOverride(agentId="eve"),
                ("eve", {}),
            ),
        }
        for label, (override, expected) in accepted.items():
            with self.subTest(label):
                self.assertEqual(
                    _requested_launch_values(self.config, role, HARNESS_ORDER, override), expected
                )

        refused: dict[str, tuple[dict[str, str | None], RoleAgentOverride | None]] = {
            "agent_not_selected": (defaults(None), None),
            "agent_not_offered": (role, RoleAgentOverride(agentId="claude")),
            "model_not_offered": (role, RoleAgentOverride(agentId="codex", modelId="gpt-z")),
            "effort_not_offered": (
                role,
                RoleAgentOverride(agentId="codex", modelId="gpt-a", effortId="max"),
            ),
            "effort_requires_model": (role, RoleAgentOverride(agentId="eve", effortId="low")),
        }
        for code, (role_defaults, override) in refused.items():
            with self.subTest(code), self.assertRaises(LaunchSelectionRefused) as raised:
                _requested_launch_values(self.config, role_defaults, ("claude",), override)
            self.assertEqual(raised.exception.code, code)
        with self.subTest("unoffered default model"), self.assertRaises(ValueError) as raised:
            _requested_launch_values(self.config, defaults("codex", "gpt-z"), HARNESS_ORDER, None)
        self.assertIn("'gpt-z'", str(raised.exception))
        unoffered_default_efforts = (
            defaults("codex", "gpt-a", "max"),
            defaults("codex", "gpt-b", "low"),
        )
        for role_defaults in unoffered_default_efforts:
            with (
                self.subTest("unoffered default effort", defaults=role_defaults),
                self.assertRaises(LaunchSelectionRefused) as raised,
            ):
                _requested_launch_values(self.config, role_defaults, HARNESS_ORDER, None)
            self.assertEqual(raised.exception.code, "effort_not_offered")
        with self.subTest("model listing unavailable passes the configured model"):
            agent, options = _requested_launch_values(
                self.config, role, HARNESS_ORDER, RoleAgentOverride(agentId="pi", modelId="x")
            )
            self.assertEqual((agent, options), ("pi", {"model": "x"}))

        with (
            patch.object(
                role_launch_preparation, "_role_defaults", return_value=(role, HARNESS_ORDER)
            ),
            patch.object(role_launch_preparation, "_resolve_workspace") as resolve_workspace,
            self.assertRaises(LaunchSelectionRefused),
        ):
            role_launch_preparation.prepare_role_handover(
                self.config,
                role_launch_preparation.RoleLaunchContext("architect", None, None, None, None),
                agent_override=RoleAgentOverride(agentId="codex", modelId="gpt-z"),
                request_id=uuid.uuid4(),
            )
        resolve_workspace.assert_not_called()


class ServiceTierCatalogTests(PaseoCatalogTestCase):
    def test_fast_is_independent_and_model_override_revalidates_capability(self) -> None:
        catalog = copy.deepcopy(CATALOG)
        model = catalog["providers"][0]["models"][0]
        model["id"] = "gpt-6.1-sol"
        model["efforts"] += [{"id": "xhigh", "label": "xhigh"}, {"id": "max", "label": "max"}]
        model["serviceTiers"] = [
            {"id": "default", "label": "Normal"},
            {"id": "priority", "label": "Fast"},
        ]
        model["features"] = [
            {
                "id": "service_tier",
                "type": "select",
                "label": "Speed",
                "value": "default",
                "options": model["serviceTiers"],
            }
        ]
        self.bridge(catalog)
        for effort in ["xhigh", "max"]:
            role = {**defaults("codex", "gpt-6.1-sol", effort), "serviceTier": "fast"}
            agent, options = _requested_launch_values(self.config, role, HARNESS_ORDER, None)
            self.assertEqual(
                (agent, options),
                ("codex", {"model": "gpt-6.1-sol", "effort": effort, "serviceTier": "priority"}),
            )
            shown = _legacy_options_fields(self.config, role, HARNESS_ORDER)
            self.assertEqual(shown["roleDefaults"]["serviceTier"], "fast")
            self.assertTrue(shown["roleDefaults"]["available"])
            with self.assertRaisesRegex(LaunchSelectionRefused, "service tier"):
                _requested_launch_values(
                    self.config,
                    role,
                    HARNESS_ORDER,
                    RoleAgentOverride(agentId="codex", modelId="gpt-b"),
                )
            self.assertEqual(
                _requested_launch_values(
                    self.config, role, HARNESS_ORDER, RoleAgentOverride(agentId="eve")
                ),
                ("eve", {}),
            )
        for tier in ["default", "priority"]:
            role = {**defaults("codex"), "serviceTier": tier}
            self.assertEqual(
                _requested_launch_values(self.config, role, HARNESS_ORDER, None),
                ("codex", {"serviceTier": tier}),
            )
        self.assertEqual(
            _requested_launch_values(self.config, defaults("codex"), HARNESS_ORDER, None),
            ("codex", {}),
        )

    def test_unsupported_tier_and_exact_unavailable_model_are_not_substituted(self) -> None:
        self.bridge()
        for tier in ["fast", "default", "unadvertised"]:
            role = {**defaults("codex", "gpt-a"), "serviceTier": tier}
            shown = _legacy_options_fields(self.config, role, HARNESS_ORDER)
            self.assertTrue(shown["roleDefaults"]["available"])
            self.assertEqual(shown["roleDefaults"]["serviceTier"], tier)
            with self.assertRaisesRegex(LaunchSelectionRefused, "service tier"):
                _requested_launch_values(
                    self.config,
                    role,
                    HARNESS_ORDER,
                    None,
                )
        with self.assertRaisesRegex(LaunchSelectionRefused, "gpt-6.1-sol"):
            _requested_launch_values(
                self.config,
                {**defaults("codex", "gpt-6.1-sol", "xhigh"), "serviceTier": "fast"},
                HARNESS_ORDER,
                None,
            )


if __name__ == "__main__":
    unittest.main()
