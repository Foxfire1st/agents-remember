"""The role-scoped task-server surface: one static allowlist per role, applied at the server.

Each case protects one part of the contract:

* the allowlist table itself -- ordered public subsequences, one union, alias, unknown role;
* the bound server -- exact advertised order per role, surviving read-only marks, and the
  read-only classification still running over a tool the role excludes;
* the binding precedence -- unbound, explainer-only, valid mixed, malformed, malformed mixed,
  including dispatch of a pruned explainer tool through the unknown-tool path;
* the Architect compact-schema size, measured on the same build beside the unbound server;
* a real MCP stdio session for a bound Worker and one for a malformed binding, so discovery,
  dispatch and the raised-call log are the protocol's own answers. The session runs the launch's
  own definition, whose forwarder starts the seat's server; it runs in a socket folder of the
  test's own, and the test ends the server it started.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import json
import os
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from agents_remember.application.agent_binding import TOOL_SERVER_NAME, AgentBinding
from agents_remember.cli.paseo_launch import tool_server_definition
from agents_remember.cli.paseo_seat_policy import preapproval_policy
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.mcp import server as server_module
from agents_remember.mcp.read_only import UnknownReadOnlyMark, read_only_hint
from agents_remember.mcp.registration.explainer_surface import EXPLAINER_BINDING_ENV
from agents_remember.mcp.seat import place
from agents_remember.mcp.server import create_server
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.models.tools.public_roster import PUBLIC_TOOLS
from agents_remember.models.tools.role_tool_scope import (
    ROLE_TOOL_ALLOWLISTS,
    role_tool_roster,
    tools_for_role,
)
from agents_remember.models.tools.tool_schema_compaction import compact_tool_schema
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver.exceptions import ToolError
from packaging.requirements import Requirement
from packaging.version import Version
from seat_forwarder_support import SeatWorld, in_private_folder

from mcp import ClientSession, StdioServerParameters

REPO = "agents-remember"
TASK = "261124_cap"
LEAF = "261124-CAP-L1"
ROLES = (
    "architect",
    "orchestrator",
    "manager",
    "worker",
    "curator",
    "reviewer",
    "consolidator",
    "investigator",
    "bootstrap",
)
# The explainer's four, in the order registration adds them.
EXPLAINER_ORDER = ("render", "define_category", "remove_category", "grade")
# Which task references each role's launch carries: sprint, master, task.
REFERENCE_SHAPES = {
    "architect": (False, False, False),
    "orchestrator": (True, False, False),
    "manager": (True, True, False),
    "worker": (True, True, True),
    "curator": (True, True, True),
    "reviewer": (True, True, True),
    "consolidator": (True, True, True),
    "investigator": (True, True, False),
    "bootstrap": (False, False, False),
}


@pytest.fixture(autouse=True)
def _no_inherited_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    """No launch binding is inherited from whoever runs the tests."""

    for key in list(os.environ):
        if key.startswith("AR_"):
            monkeypatch.delenv(key, raising=False)


def _world(root: Path) -> tuple[McpRuntimeConfig, Path]:
    """A coordination root with one repository and one explainer leaf environment."""

    (root / "tasks" / REPO / TASK).mkdir(parents=True, exist_ok=True)
    (root / "repo").mkdir(exist_ok=True)
    (root / "memory").mkdir(exist_ok=True)
    workspace = root / "explainer" / REPO / TASK / LEAF
    workspace.mkdir(parents=True)
    config = McpRuntimeConfig(
        config_path=root / "settings.json",
        coordination_root=root,
        workspace_root=root / "workspace",
        transcript_root=root / "transcripts",
        repositories={
            REPO: RepositoryScope(repo_id=REPO, path=root / "repo", memory_root=root / "memory")
        },
    )
    return config, workspace


def _binding(role: str, *, agent_id: str = "3b7c1d2e-5f4a-4c6b-9d8e-0a1b2c3d4e5f") -> AgentBinding:
    """One launch binding of ``role``, built by the product's own type."""

    sprint, master, task = REFERENCE_SHAPES[role]
    return AgentBinding(
        agent_id=agent_id,
        role=role,
        request_id="9f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a",
        report_path="/tmp/seat-report.md",
        sprint_ref=TaskDocumentRef(repository=REPO, path=f"{TASK}/task.json") if sprint else None,
        master_ref=TaskDocumentRef(repository=REPO, path="task.json") if master else None,
        task_ref=TaskDocumentRef(repository=REPO, path=f"{TASK}/{LEAF}.json") if task else None,
    )


def _bind(monkeypatch: pytest.MonkeyPatch, binding: AgentBinding) -> None:
    for key, value in binding.environment().items():
        monkeypatch.setenv(key, value)


def _explainer_binding(workspace: Path) -> str:
    return json.dumps(
        {
            "capability": "explainer",
            "agent": "ca6f591f-1b27-4554-a530-0cca576b7529",
            "request": "req-1",
            "repository": REPO,
            "task": TASK,
            "leaf": LEAF,
            "workspace": str(workspace),
            "generation": 1,
            "seat": "ca6f591f-1b27-4554-a530-0cca576b7529",
        }
    )


def _tools(server: Any) -> list[Any]:
    return asyncio.run(server.list_tools())


def _advertised(server: Any) -> tuple[str, ...]:
    return tuple(tool.name for tool in _tools(server))


def _compact_bytes(tools: list[Any]) -> int:
    """The measured metric: compact UTF-8 JSON of every advertised tool, as the wire serializes it."""

    return sum(
        len(
            json.dumps(
                tool.model_dump(mode="json", by_alias=True, exclude_none=True),
                separators=(",", ":"),
            ).encode("utf-8")
        )
        for tool in tools
    )


def test_every_allowlist_is_an_ordered_public_subsequence_and_the_union_is_the_roster() -> None:
    for role, allowlist in ROLE_TOOL_ALLOWLISTS.items():
        assert allowlist, f"{role} declares no tool"
        assert len(set(allowlist)) == len(allowlist), f"{role} names a tool twice"
        assert set(allowlist) <= set(PUBLIC_TOOLS), f"{role} names a tool outside the roster"
        ordered = tuple(name for name in PUBLIC_TOOLS if name in allowlist)
        assert allowlist == ordered, f"{role} is not in PUBLIC_TOOLS order"

    union: set[str] = set()
    for allowlist in ROLE_TOOL_ALLOWLISTS.values():
        union.update(allowlist)
    assert union == set(PUBLIC_TOOLS)
    assert set(ROLE_TOOL_ALLOWLISTS) == set(ROLES)

    # Manager keeps the tools the curated lifecycle depends on beside each other in wire order.
    manager = ROLE_TOOL_ALLOWLISTS["manager"]
    start = manager.index("task_doc")
    assert manager[start : start + 5] == (
        "task_doc",
        "curator_coherence",
        "closeout_queue",
        "role_start",
        "role_start_set",
    )

    # The supported earlier spelling resolves to the one Investigator entry.
    assert tools_for_role("system-specialist") == tools_for_role("investigator")
    assert role_tool_roster(None) == PUBLIC_TOOLS
    assert role_tool_roster("worker") == tools_for_role("worker")
    with pytest.raises(ValueError, match="no canonical tool allowlist"):
        tools_for_role("not-a-role")


@pytest.mark.parametrize("role", [*ROLES, "system-specialist"])
def test_a_bound_server_advertises_only_its_roles_tools_in_public_order(
    tmp_path: Path, role: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _workspace = _world(tmp_path)
    canonical = "investigator" if role == "system-specialist" else role
    # The alias spelling is what the launch is given; the allowlist answers the canonical role.
    _bind(monkeypatch, _binding(canonical))
    monkeypatch.setenv("AR_ROLE", role)

    server = create_server(config)
    tools = _tools(server)

    assert tuple(tool.name for tool in tools) == tools_for_role(canonical)
    for tool in tools:
        assert tool.annotations is not None, f"{tool.name} is advertised unmarked"
        assert tool.annotations.read_only_hint is read_only_hint(tool.name)


def test_an_unbound_server_keeps_the_whole_public_roster(tmp_path: Path) -> None:
    config, _workspace = _world(tmp_path)
    assert _advertised(create_server(config)) == PUBLIC_TOOLS


def test_an_explainer_only_launch_keeps_the_public_roster_then_its_four_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, workspace = _world(tmp_path)
    monkeypatch.setenv(EXPLAINER_BINDING_ENV, _explainer_binding(workspace))

    assert _advertised(create_server(config)) == (*PUBLIC_TOOLS, *EXPLAINER_ORDER)


def test_a_valid_mixed_launch_serves_the_roles_tools_then_the_explainers_four(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, workspace = _world(tmp_path)
    _bind(monkeypatch, _binding("worker"))
    monkeypatch.setenv(EXPLAINER_BINDING_ENV, _explainer_binding(workspace))

    assert _advertised(create_server(config)) == (*tools_for_role("worker"), *EXPLAINER_ORDER)


def test_a_malformed_mixed_launch_prunes_the_explainers_tools_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The seat guard no longer answers for a tool the malformed binding removed."""

    config, workspace = _world(tmp_path)
    monkeypatch.setenv("AR_EXPLAINER_WORKSPACE", str(workspace))
    monkeypatch.setenv(EXPLAINER_BINDING_ENV, _explainer_binding(workspace))
    _bind(monkeypatch, _binding("worker", agent_id="not-a-minted-id"))

    server = create_server(config)
    assert _advertised(server) == ("server_info",)
    with pytest.raises(ToolError, match="Unknown tool: render"):
        asyncio.run(server.call_tool("render", {}))


def test_a_read_only_mark_still_validates_a_tool_the_role_excludes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The classification runs over the whole registered surface, before the role narrows it."""

    config, _workspace = _world(tmp_path)
    _bind(monkeypatch, _binding("worker"))

    def register_unclassified(server: Any, _config: McpRuntimeConfig) -> None:
        @server.tool()
        def unclassified_probe(value: str) -> dict[str, str]:
            """An unclassified tool: excluded for a Worker and still unmarked."""

            return {"value": value}

    monkeypatch.setattr(
        server_module, "TOOL_REGISTRARS", (*server_module.TOOL_REGISTRARS, register_unclassified)
    )

    with pytest.raises(UnknownReadOnlyMark, match="unclassified_probe"):
        create_server(config)


# (role or None for unbound, pre-compaction baseline bytes, enforced compact ceiling bytes).
COMPACT_BYTE_BUDGETS: tuple[tuple[str | None, int, int], ...] = (
    ("manager", 59_618, 45_000),
    ("architect", 43_988, 34_000),
    ("orchestrator", 43_819, 34_000),
    ("curator", 32_736, 25_000),
    ("reviewer", 25_655, 19_500),
    ("investigator", 18_457, 14_500),
    ("worker", 14_045, 11_000),
    ("bootstrap", 9_027, 7_500),
    (None, 72_590, 55_000),
)
MAX_RAW_TOOL_DESCRIPTION_CHARS = 500


def _clear_ar_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("AR_"):
            monkeypatch.delenv(key, raising=False)


def test_the_architect_schema_budget_holds_on_the_bound_and_unbound_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every role and the unbound server stay below their baselines, ceilings, and uncompacted size."""

    config, _workspace = _world(tmp_path)
    unbound_tools = _tools(create_server(config))
    unbound_bytes = _compact_bytes(unbound_tools)
    for tool in unbound_tools:
        raw_len = len(tool.description or "")
        assert raw_len <= MAX_RAW_TOOL_DESCRIPTION_CHARS, (
            f"{tool.name} raw description is {raw_len} chars > {MAX_RAW_TOOL_DESCRIPTION_CHARS}"
        )

    for role, baseline, ceiling in COMPACT_BYTE_BUDGETS:
        _clear_ar_env(monkeypatch)
        if role is None:
            measured = unbound_bytes
        else:
            _bind(monkeypatch, _binding(role))
            measured = _compact_bytes(_tools(create_server(config)))
            assert measured < unbound_bytes, f"{role} ({measured} B) >= unbound ({unbound_bytes} B)"
        label = role or "unbound"
        assert measured <= ceiling, f"{label} measured {measured} B > ceiling {ceiling} B"
        assert measured < baseline, f"{label} measured {measured} B >= baseline {baseline} B"

    _clear_ar_env(monkeypatch)
    monkeypatch.setattr(server_module, "_compact_server_tool_schemas", lambda _server: None)
    uncompacted_bytes = _compact_bytes(_tools(create_server(config)))
    assert unbound_bytes < uncompacted_bytes, (
        f"compacted ({unbound_bytes} B) >= uncompacted ({uncompacted_bytes} B)"
    )


def test_the_bound_grant_and_the_advertised_surface_are_the_same_ordered_tuple() -> None:
    """Codex grants from the same table the server narrows with, per role."""

    for role in ROLES:
        policy = preapproval_policy("codex", TOOL_SERVER_NAME, role=role)
        assert policy is not None
        assert tuple(grant["tool"] for grant in policy["preapproved"]) == tools_for_role(role)
    full = preapproval_policy("codex", TOOL_SERVER_NAME)
    assert full is not None
    assert tuple(grant["tool"] for grant in full["preapproved"]) == PUBLIC_TOOLS
    claude = preapproval_policy("claude", TOOL_SERVER_NAME, role="worker")
    assert claude is not None
    assert tuple(grant["tool"] for grant in claude["preapproved"]) == ("server_info",)


def _settings_world(root: Path) -> Path:
    """A real settings file and coordination root for a stdio child."""

    for folder in ("coordination", "projects", "transcripts"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    (root / "coordination" / "tasks" / REPO / TASK).mkdir(parents=True, exist_ok=True)
    (root / "coordination" / "repo").mkdir(exist_ok=True)
    (root / "coordination" / "memory").mkdir(exist_ok=True)
    settings = root / "settings.json"
    settings.write_text(
        json.dumps(
            {
                "coordinationRoot": str(root / "coordination"),
                "workspaceRoot": str(root / "projects"),
                "transcriptRoot": str(root / "transcripts"),
                "repositories": {
                    REPO: {
                        "path": str(root / "coordination" / "repo"),
                        "memoryRoot": str(root / "coordination" / "memory"),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return settings


@pytest.fixture
def seat_world() -> Iterator[SeatWorld]:
    """A socket folder of the test's own; its end ends every seat server the test started."""

    world = SeatWorld()
    try:
        yield world
    finally:
        world.close()


def _stdio_server(
    root: Path, binding: AgentBinding, world: SeatWorld
) -> tuple[StdioServerParameters, dict[str, Any]]:
    """The launch's definition, its forwarder run with ``world``'s folder as the user's socket folder.

    The forwarder starts the seat's server detached; in the user's own folder it would outlive the
    test and take a socket there. The server idles out after a second, and ``world`` ends it.
    """

    definition = tool_server_definition(_settings_world(root), binding)
    assert definition["command"] == sys.executable
    started = in_private_folder(
        definition,
        world.launcher,
        world.folder,
        *world.entry_with_idle(definition["args"][2], 1.0),
    )
    server = StdioServerParameters(
        command=started["command"],
        args=started["args"],
        env=started["env"],
        cwd=root / "projects",
    )
    return server, definition


def _assert_only_the_tests_folder_was_used(world: SeatWorld, definition: dict[str, Any]) -> None:
    """The seat's server took its socket in the test's folder, and none in the user's folders."""

    arguments = definition["args"]
    seat = arguments[arguments.index("--seat") + 1]
    settings = arguments[arguments.index("--config") + 1]
    prefix = f"{place.seat_key(seat, settings)}."
    assert any(name.startswith(prefix) for name in world.files()), world.files()
    for folder in place.folder_candidates(os.getuid()):
        with contextlib.suppress(FileNotFoundError):
            assert not [name for name in os.listdir(folder) if name.startswith(prefix)], folder


def _raised_rows(root: Path) -> list[dict[str, Any]]:
    """Every raised-call row the child wrote, in order."""

    rows: list[dict[str, Any]] = []
    for path in sorted((root / "transcripts").glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def test_a_real_stdio_session_advertises_and_dispatches_only_the_bound_roles_tools(
    tmp_path: Path, seat_world: SeatWorld
) -> None:
    root = tmp_path / "world"
    server, definition = _stdio_server(root, _binding("worker"), seat_world)

    async def exercise() -> tuple[tuple[str, ...], bool, bool]:
        async with (
            stdio_client(server) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            _assert_only_the_tests_folder_was_used(seat_world, definition)
            before = await session.call_tool("role_start", {"role": "worker"})
            listed = await session.list_tools()
            after = await session.call_tool("role_start", {"role": "worker"})
            return (
                tuple(tool.name for tool in listed.tools),
                bool(before.is_error),
                bool(after.is_error),
            )

    names, before_error, after_error = asyncio.run(exercise())

    assert names == tools_for_role("worker")
    assert (before_error, after_error) == (True, True)
    raised = [row for row in _raised_rows(root) if row.get("tool") == "role_start"]
    assert len(raised) == 2, raised
    assert {row.get("code") for row in raised} == {"raised"}
    assert {row.get("ok") for row in raised} == {False}


def test_a_real_stdio_session_on_a_malformed_binding_serves_only_server_info(
    tmp_path: Path, seat_world: SeatWorld
) -> None:
    root = tmp_path / "bad-world"
    server, definition = _stdio_server(
        root, _binding("worker", agent_id="not-a-minted-id"), seat_world
    )

    async def exercise() -> tuple[Any, tuple[str, ...], Any, list[Any]]:
        async with (
            stdio_client(server) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            opened = await session.initialize()
            _assert_only_the_tests_folder_was_used(seat_world, definition)
            listed = await session.list_tools()
            info = await session.call_tool("server_info", {})
            siblings = [await session.call_tool(name, {}) for name in ("task_doc", "render")]
            return opened.instructions, tuple(tool.name for tool in listed.tools), info, siblings

    instructions, names, info, siblings = asyncio.run(exercise())

    assert instructions is None
    assert names == ("server_info",)
    assert info.is_error is True
    assert any("AR_PASEO_AGENT_ID" in getattr(content, "text", "") for content in info.content)
    for sibling in siblings:
        assert sibling.is_error is True
        assert any("Unknown tool" in getattr(content, "text", "") for content in sibling.content)


def test_a_real_stdio_manager_session_lists_32_compacted_tools_and_validates_calls(
    tmp_path: Path, seat_world: SeatWorld
) -> None:
    """A bound Manager over real stdio gets all 32 compacted tools with unchanged Pydantic validation."""

    root = tmp_path / "manager-world"
    server, definition = _stdio_server(root, _binding("manager"), seat_world)

    async def exercise() -> tuple[list[Any], Any, Any]:
        async with (
            stdio_client(server) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            _assert_only_the_tests_folder_was_used(seat_world, definition)
            listed = await session.list_tools()
            bad_coherence = await session.call_tool("curator_coherence", {})
            bad_control = await session.call_tool("worktree_operation_control", {})
            return list(listed.tools), bad_coherence, bad_control

    tools, bad_coherence, bad_control = asyncio.run(exercise())
    names = tuple(tool.name for tool in tools)

    assert len(names) == 32
    assert names == tools_for_role("manager")
    assert {"curator_coherence", "worktree_operation_control"} <= set(names)
    for tool in tools:
        assert tool.input_schema == compact_tool_schema(tool.input_schema)
        assert "title" not in tool.input_schema
    assert bad_coherence.is_error is True
    assert bad_control.is_error is True


def test_installed_mcp_meets_declared_floor_and_server_lists_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Installed mcp meets mcp/pyproject.toml's floor (>=2.3.0,<3) and serves tools."""

    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    dependencies = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))["project"][
        "dependencies"
    ]
    mcp_reqs = [Requirement(dep) for dep in dependencies if Requirement(dep).name.lower() == "mcp"]
    assert len(mcp_reqs) == 1
    specifier = mcp_reqs[0].specifier
    floors = [Version(spec.version) for spec in specifier if spec.operator == ">="]
    ceilings = [Version(spec.version) for spec in specifier if spec.operator == "<"]
    assert len(floors) == 1
    assert floors[0] >= Version("2.3.0")
    assert Version("3") in ceilings

    installed = Version(importlib.metadata.version("mcp"))
    assert installed >= floors[0]
    assert installed in specifier
    assert hasattr(server_module.MCPServer, "remove_tool")

    config, _ = _world(tmp_path)
    unbound = create_server(config)
    unbound_names = tuple(tool.name for tool in asyncio.run(unbound.list_tools()))
    assert unbound_names == PUBLIC_TOOLS

    _bind(monkeypatch, _binding("worker"))
    scoped = create_server(config)
    scoped_names = tuple(tool.name for tool in asyncio.run(scoped.list_tools()))
    assert scoped_names == tools_for_role("worker")


def test_composition_manifest_role_tools_match_allowlists_and_runtime_copy() -> None:
    """Every canonical role's manifest tools match ROLE_TOOL_ALLOWLISTS in PUBLIC_TOOLS order."""

    repo_root = Path(__file__).resolve().parents[2]
    manifest_rel = Path("skills/l-01-agent-lifecycles/composition-manifest.json")
    source_manifest = repo_root / manifest_rel
    runtime_manifest = repo_root / "mcp/src/agents_remember/package_data/runtime" / manifest_rel

    source_bytes = source_manifest.read_bytes()
    assert source_bytes == runtime_manifest.read_bytes(), (
        f"{runtime_manifest} drifted from {source_manifest}"
    )

    manifest = json.loads(source_bytes.decode("utf-8"))
    roles = manifest["roles"]
    assert set(roles) == set(ROLES)
    for role in ROLES:
        declared = roles[role]["tools"]
        expected = list(ROLE_TOOL_ALLOWLISTS[role])
        assert declared == expected, f"{role} manifest tools differ from ROLE_TOOL_ALLOWLISTS"
        ordered = [name for name in PUBLIC_TOOLS if name in declared]
        assert declared == ordered, f"{role} manifest tools are not in PUBLIC_TOOLS order"
