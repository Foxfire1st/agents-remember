"""Installed stale builds refuse publication while retaining useful reads and previews."""

from __future__ import annotations

import json
import sys
import unittest
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import agents_remember.serving as serving_package
from agents_remember.application.runtime.install import RuntimeInstallRequest, run_runtime_install
from agents_remember.application.task_docs import task_doc_tools
from agents_remember.application.task_docs.task_doc_tools import VALID_OPERATIONS
from agents_remember.application.tool_answer_log import tool_call_context
from agents_remember.application.tool_build_currentness import tool_build_currentness
from agents_remember.application.tool_response import complete_tool_response
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.mcp import serving_way
from agents_remember.mcp.build_staleness import is_stale_build_write, stale_build_import_refusal
from agents_remember.mcp.registration import lazy
from agents_remember.mcp.server import AgentsRememberMCP
from agents_remember.mcp.tools.core import runtime_install_payload
from agents_remember.models.build_currentness import BuildCurrentnessPayload
from agents_remember.models.tokens import count_response_tokens
from agents_remember.serving import build_currentness as currentness
from agents_remember.serving.build_info import ServingBuild, runtime_source_digest
from agents_remember.serving.daemon import DaemonState, EnsureResult
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent
from test_tool_answer_rows_quality import _scoped_pair

from mcp import Client

_STALE = BuildCurrentnessPayload(
    mode="installed",
    state="stale",
    loadedDigest="a" * 64,
    installedDigest="b" * 64,
    firstSeenAt="2026-11-05T00:00:00Z",
    remedy="Restart or reconnect this MCP server.",
)


def _answer(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        return result
    if isinstance(result, CallToolResult):
        if result.structured_content is not None:
            return result.structured_content
        first = result.content[0]
        assert isinstance(first, TextContent)
        return json.loads(first.text)
    if isinstance(result, tuple):
        return result[1]
    return json.loads(result[0].text)


class MCPBuildStalenessTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_refusal_is_structured_over_the_mcp_transport(self) -> None:
        with TemporaryDirectory() as directory:
            _, config, _ = _scoped_pair(Path(directory))
            server = AgentsRememberMCP("stale-wire-test")
            server._agents_remember_config = config
            entered: list[bool] = []

            @server.tool(name="worktree_closeout_apply")
            def writer() -> dict[str, Any]:
                entered.append(True)
                return {"ok": True}

            with (
                patch("agents_remember.mcp.server.build_currentness", return_value=_STALE),
                patch("agents_remember.mcp.server.server_startup.start_after_discovery"),
            ):
                async with Client(server, mode="legacy") as client:
                    result = await client.call_tool("worktree_closeout_apply", {})
            self.assertFalse(result.is_error)
            self.assertEqual(entered, [])
            self.assertIsNone(result.structured_content)
            answer = _answer(result)
            self.assertEqual(answer["code"], "server-build-stale")
            self.assertEqual(answer["buildCurrentness"]["state"], "stale")

    async def test_each_publication_refuses_before_its_handler_and_dry_run_answers(self) -> None:
        publications = (
            "worktree_closeout_apply",
            "worktree_integrate",
            "worktree_checkpoint_landing",
            "worktree_record_landing",
            "direct_landing",
            "worktree_sync",
            "lifecycle_finalize_task",
            "citation_note_revision",
            "citation_fix",
            "route_index_refresh",
            "memory_init",
            "memory_baseline_adopt",
            "memory_carryover_apply",
            "task_reopen",
            "knowledge_write",
            "task_doc",
            "curator_coherence",
        )
        with TemporaryDirectory() as directory:
            _, config, _ = _scoped_pair(Path(directory))
            server = AgentsRememberMCP("staleness-test")
            server._agents_remember_config = config
            entered: list[str] = []

            def writer(
                dry_run: bool = False,
                commit: bool = False,
                operation: str = "set_step",
                request: dict[str, str] | None = None,
            ) -> dict[str, Any]:
                entered.append("entered")
                return complete_tool_response("runtime_install", {"ok": True})

            for name in publications:
                server.add_tool(writer, name=name)
            with (
                patch("agents_remember.mcp.server.build_currentness", return_value=_STALE),
                patch("agents_remember.mcp.server.server_startup.start_after_discovery"),
            ):
                for name in publications:
                    with self.subTest(tool=name):
                        args: dict[str, Any] = {}
                        if name == "knowledge_write":
                            args["commit"] = True
                        if name == "curator_coherence":
                            args["request"] = {"action": "publish"}
                        before = len(entered)
                        refused = _answer(await server.call_tool(name, args))
                        self.assertEqual(len(entered), before)
                        self.assertFalse(refused["ok"])
                        self.assertEqual(refused["code"], "server-build-stale")
                        self.assertIn("a" * 64, refused["error"])
                        self.assertIn("b" * 64, refused["error"])
                        self.assertIn("Restart or reconnect", refused["error"])
                        self.assertEqual(refused["buildCurrentness"]["state"], "stale")
                        preview = _answer(await server.call_tool(name, {**args, "dry_run": True}))
                        self.assertTrue(preview["ok"])
                        self.assertEqual(len(entered), before + 1)
                        self.assertEqual(preview["buildCurrentness"]["state"], "stale")

    async def test_reads_messages_planning_and_unknown_tools_are_not_publication(self) -> None:
        answered = (
            ("server_info", {}),
            ("read_ar_files", {}),
            ("role_message", {}),
            ("knowledge_write", {"commit": False}),
            ("curator_coherence", {"request": {"action": "status"}}),
            ("curator_coherence", {"request": {"action": "validate"}}),
            ("curator_coherence", {"request": {"action": "prepare"}}),
            ("citation_fix", {"mode": "poll"}),
            ("not_a_publication", {}),
        )
        for name, arguments in answered:
            with self.subTest(tool=name, args=arguments):
                self.assertFalse(is_stale_build_write(name, arguments))
        with TemporaryDirectory() as directory:
            _, config, _ = _scoped_pair(Path(directory))
            server = AgentsRememberMCP("allowed-test")
            server._agents_remember_config = config

            @server.tool(name="role_message")
            def message() -> dict[str, Any]:
                return complete_tool_response("runtime_install", {"ok": True})

            with patch("agents_remember.mcp.server.server_startup.start_after_discovery"):
                for reading in (
                    _STALE,
                    None,
                    BuildCurrentnessPayload(mode="installed", state="unknown"),
                ):
                    with patch(
                        "agents_remember.mcp.server.build_currentness", return_value=reading
                    ):
                        answer = _answer(await server.call_tool("role_message", {}))
                        self.assertTrue(answer["ok"])
                        self.assertEqual("buildCurrentness" in answer, reading is _STALE)

    def test_task_document_publication_excludes_the_declared_read(self) -> None:
        for operation in VALID_OPERATIONS:
            with self.subTest(operation=operation):
                self.assertEqual(
                    is_stale_build_write("task_doc", {"operation": operation}),
                    operation != "linkage_report",
                )
                self.assertFalse(
                    is_stale_build_write("task_doc", {"operation": operation, "dry_run": True})
                )
        self.assertFalse(is_stale_build_write("task_doc", {"operation": "unknown"}))

    def test_public_preview_keeps_every_host_action_in_its_named_log(self) -> None:
        with TemporaryDirectory() as directory:
            _, config, _ = _scoped_pair(Path(directory))
            actions = [f"write daemon.preview.setting_{number} = false" for number in range(50)]
            full = {"ok": True, "dryRun": True, "host": {"ok": True, "changes": actions}}
            with (
                patch("agents_remember.mcp.tools.core.run_runtime_install", return_value=full),
                tool_call_context("runtime_install", {"dry_run": True}, config=config),
            ):
                answer = runtime_install_payload(config, RuntimeInstallRequest(dry_run=True))
            self.assertNotIn("reportPath", answer)
            retained = json.loads(Path(answer["log"]).read_text(encoding="utf-8"))
            self.assertEqual(retained["host"]["changes"], actions)
            self.assertEqual(len(retained["host"]["changes"]), 50)

    def test_stale_annotation_survives_answer_overflow(self) -> None:
        with tool_build_currentness(_STALE):
            answer = complete_tool_response(
                "runtime_install", {"ok": True, "messages": ["x " * 2000]}
            )
        self.assertTrue(answer["overflow"])
        self.assertEqual(answer["buildCurrentness"]["state"], "stale")
        self.assertLessEqual(count_response_tokens(answer), 400)

    def test_runtime_install_previews_dashboard_without_restarting_and_reports_failures(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            _, config, _ = _scoped_pair(Path(directory))
            state = DaemonState(
                pid=123,
                host="localhost",
                port=8765,
                version="test",
                config_path=str(config.config_path),
                log_path="dashboard.log",
                started_at="2026-11-05T00:00:00Z",
                source_digest="a" * 64,
            )
            with (
                patch(
                    "agents_remember.application.runtime.install.install_runtime_from_config",
                    side_effect=lambda *_: {"ok": True},
                ),
                patch(
                    "agents_remember.serving.paseo.paseo_install.install_host",
                    return_value={"ok": True},
                ),
                patch(
                    "agents_remember.application.runtime.install.server_inventory", return_value=[]
                ),
                patch(
                    "agents_remember.application.runtime.install.plan_running_dashboard",
                    return_value=EnsureResult("would-restart", state, "digest changed"),
                ) as preview,
                patch(
                    "agents_remember.application.runtime.install.ensure_running_dashboard",
                    return_value=EnsureResult("failed", state, "restart failed"),
                ) as ensure,
            ):
                planned = run_runtime_install(config, RuntimeInstallRequest(dry_run=True))
                preview.assert_called_once_with(config)
                ensure.assert_not_called()
                self.assertTrue(planned["ok"])
                self.assertEqual(planned["dashboard"]["action"], "would-restart")
                real = run_runtime_install(config, RuntimeInstallRequest(dry_run=False))
                ensure.assert_called_once_with(config)
                self.assertFalse(real["ok"])
                self.assertEqual(real["dashboard"]["detail"], "restart failed")
                self.assertEqual(real["dashboard"]["pid"], 123)
                self.assertEqual(real["runningServers"], [])

    def test_an_import_refusal_without_a_cause_is_punctuated_and_warns_by_default(self) -> None:
        """No failure detail leaves no dangling colon, and the safe warning is the default."""
        answer = stale_build_import_refusal("role_start", _STALE)
        self.assertFalse(answer["ok"])
        self.assertEqual(answer["code"], "server-build-stale")
        self.assertIn("loaded its build.", answer["error"])
        self.assertNotIn("loaded its build:", answer["error"])
        self.assertIn("partial side effects may have occurred", answer["error"])
        self.assertNotIn("Nothing was published or changed", answer["error"])


def _server(root: Path) -> AgentsRememberMCP:
    """A server on a disposable settings root whose tools carry the production read-only marks."""
    server = AgentsRememberMCP("stale-import-test", enforce_read_only_marks=True)
    server._agents_remember_config = McpRuntimeConfig(
        config_path=root / "settings.json",
        coordination_root=root / "coordination",
        workspace_root=root,
        transcript_root=root / "logs",
    )
    return server


@contextmanager
def _absent(module: Any, name: str) -> Iterator[None]:
    """Make ``name`` unimportable from an already-loaded module, as a mixed-version tree does."""
    sentinel = object()
    original = module.__dict__.get(name, sentinel)
    module.__dict__.pop(name, None)
    try:
        yield
    finally:
        if original is not sentinel:
            module.__dict__[name] = original


def _missing_builder_failure() -> BaseException:
    """A lazy lookup miss carrying the name no payload module holds."""
    try:
        builder = lazy.tools.not_a_payload_builder_any_module_carries
    except AttributeError as error:
        return error
    raise AssertionError(f"the lazy view answered {builder!r}")


_IMPORT_FAILURE = (
    "cannot import name 'FILE_GONE_REASON' from "
    "'agents_remember.application.knowledge_reader.marks'"
)


def _import_failure() -> BaseException:
    return ImportError(_IMPORT_FAILURE)


def _raising_reader(failure: BaseException) -> Callable[[], dict[str, Any]]:
    """A read tool whose handler raises what a mixed-version tree cannot load."""

    def reader() -> dict[str, Any]:
        raise failure

    return reader


def _assert_import_refusal(
    test: unittest.TestCase,
    answer: dict[str, Any],
    *,
    loaded: str,
    installed: str,
    reason: str,
) -> None:
    """The structured non-publication refusal, with both digests and a named cause."""
    test.assertFalse(answer["ok"])
    test.assertEqual(answer["code"], "server-build-stale")
    test.assertIn(str(loaded), answer["error"])
    test.assertIn(str(installed), answer["error"])
    test.assertIn(reason, answer["error"])
    # A module that never loaded published nothing: the refusal says so and never asks the
    # caller to restart before publishing.
    test.assertIn("Nothing was published or changed", answer["error"])
    test.assertIn("call the tool again", answer["error"])
    test.assertNotIn("before publishing changes", answer["error"])
    test.assertEqual(answer["buildCurrentness"]["state"], "stale")


def _assert_mutating_import_refusal(
    test: unittest.TestCase,
    answer: dict[str, Any],
    *,
    loaded: str,
    installed: str,
    reason: str,
) -> None:
    """The stale-build refusal for a mutating handler that had already started."""
    test.assertFalse(answer["ok"])
    test.assertEqual(answer["code"], "server-build-stale")
    test.assertIn(str(loaded), answer["error"])
    test.assertIn(str(installed), answer["error"])
    test.assertIn(reason, answer["error"])
    # A started mutating call may have landed part of its work: the answer never claims it did
    # not, and it never offers the blind retry that only the pre-handler case may advise.
    test.assertNotIn("Nothing was published or changed", answer["error"])
    test.assertNotIn("before publishing changes", answer["error"])
    test.assertNotIn("call the tool again", answer["error"])
    test.assertIn("partial side effects may have occurred", answer["error"])
    test.assertIn("Verify and reconcile the tool's state before retrying", answer["error"])
    test.assertEqual(answer["buildCurrentness"]["state"], "stale")


def _add_failing_role_start(
    server: AgentsRememberMCP, handler_kind: str, entered: list[str]
) -> None:
    """A sync or async mutating handler that records its entry, then fails its lazy import."""
    if handler_kind == "sync":

        def role_start() -> dict[str, Any]:
            entered.append("entered")
            raise ImportError(_IMPORT_FAILURE)

        server.add_tool(role_start, name="role_start")
        return

    async def role_start_async() -> dict[str, Any]:
        entered.append("entered")
        raise ImportError(_IMPORT_FAILURE)

    server.add_tool(role_start_async, name="role_start")


@contextmanager
def _checkout_after_a_source_change(root: Path) -> Iterator[tuple[ServingBuild, str]]:
    """An editable checkout whose cached current reading predates a source change on disk."""
    checkout = root / "checkout"
    package = checkout / "mcp" / "src" / "agents_remember"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("VALUE = 'A'\n")
    (checkout / "mcp" / "pyproject.toml").touch()
    (checkout / ".git").mkdir()
    build = ServingBuild(
        version="0",
        commit=None,
        booted_at="2026-12-05T00:00:00Z",
        source_digest=runtime_source_digest(package),
        package_root=str(package),
    )
    # The process read this root as current before the change, as a status call would; that
    # reading stays cached for its 30 seconds.
    assert currentness.inspect_build(build).state == "current"
    (package / "__init__.py").write_text("VALUE = 'B'\n")
    assert currentness.inspect_build(build).state == "current"
    yield build, str(runtime_source_digest(package))


def _direct_answer(result: Any) -> CallToolResult:
    """The direct result of a tool call: a request for input is never the answer under test."""
    assert isinstance(result, CallToolResult)
    return result


class StaleImportRecoveryTests(unittest.IsolatedAsyncioTestCase):
    """A mixed-version lazy-import failure answers on a stale build, and only there."""

    async def test_a_stale_read_names_the_import_failure_and_never_claims_a_publication(
        self,
    ) -> None:
        for way, guidance in (
            (serving_way.ServingWay(), "Restart or reconnect this MCP server"),
            (
                serving_way.ServingWay(serving_way.SEAT_SERVER),
                "Reconnect the tool server in this thread, or reload the seat",
            ),
        ):
            with self.subTest(way=way.way), TemporaryDirectory() as directory:
                server = _server(Path(directory))
                server.add_tool(
                    _raising_reader(ImportError(_IMPORT_FAILURE)), name="knowledge_read"
                )
                with (
                    patch("agents_remember.mcp.server.build_currentness", return_value=_STALE),
                    patch("agents_remember.mcp.server.server_startup.start_after_discovery"),
                    patch.object(serving_way, "_declared", way),
                ):
                    result = await server.call_tool("knowledge_read", {})
                self.assertFalse(_direct_answer(result).is_error)
                answer = _answer(result)
                _assert_import_refusal(
                    self,
                    answer,
                    loaded="a" * 64,
                    installed="b" * 64,
                    reason="FILE_GONE_REASON",
                )
                self.assertIn(guidance, answer["error"])

    async def test_a_stale_async_read_is_answered_the_same_way(self) -> None:
        with TemporaryDirectory() as directory:
            server = _server(Path(directory))

            async def reader() -> dict[str, Any]:
                raise ImportError(_IMPORT_FAILURE)

            server.add_tool(reader, name="knowledge_read")
            with (
                patch("agents_remember.mcp.server.build_currentness", return_value=_STALE),
                patch("agents_remember.mcp.server.server_startup.start_after_discovery"),
            ):
                result = await server.call_tool("knowledge_read", {})
        self.assertFalse(_direct_answer(result).is_error)
        _assert_import_refusal(
            self,
            _answer(result),
            loaded="a" * 64,
            installed="b" * 64,
            reason="FILE_GONE_REASON",
        )

    async def test_a_publication_classified_before_its_owner_loads_is_answered_the_same_way(
        self,
    ) -> None:
        """The pre-dispatch publication check loads its owner lazily; that load can fail too."""
        with TemporaryDirectory() as directory:
            server = _server(Path(directory))
            entered: list[str] = []

            def writer(operation: str = "set_step") -> dict[str, Any]:
                entered.append(operation)
                return complete_tool_response("task_doc", {"ok": True})

            server.add_tool(writer, name="task_doc")
            with (
                patch("agents_remember.mcp.server.build_currentness", return_value=_STALE),
                patch("agents_remember.mcp.server.server_startup.start_after_discovery"),
                _absent(task_doc_tools, "VALID_OPERATIONS"),
            ):
                result = await server.call_tool("task_doc", {"operation": "set_step"})
        self.assertEqual(entered, [])
        self.assertFalse(_direct_answer(result).is_error)
        answer = _answer(result)
        _assert_import_refusal(
            self, answer, loaded="a" * 64, installed="b" * 64, reason="VALID_OPERATIONS"
        )

    def test_a_missing_payload_builder_is_a_typed_attribute_error(self) -> None:
        failure = _missing_builder_failure()
        self.assertIsInstance(failure, AttributeError)
        self.assertEqual(type(failure).__name__, "LazyToolLookupError")
        self.assertIn("not_a_payload_builder_any_module_carries", str(failure))

    async def test_a_stale_lazy_lookup_miss_is_answered_the_same_way(self) -> None:
        with TemporaryDirectory() as directory:
            server = _server(Path(directory))

            def reader() -> dict[str, Any]:
                raise _missing_builder_failure()

            server.add_tool(reader, name="knowledge_read")
            with (
                patch("agents_remember.mcp.server.build_currentness", return_value=_STALE),
                patch("agents_remember.mcp.server.server_startup.start_after_discovery"),
            ):
                result = await server.call_tool("knowledge_read", {})
        self.assertFalse(_direct_answer(result).is_error)
        answer = _answer(result)
        self.assertEqual(answer["code"], "server-build-stale")
        self.assertIn("LazyToolLookupError", answer["error"])
        self.assertIn("not_a_payload_builder_any_module_carries", answer["error"])
        self.assertEqual(answer["buildCurrentness"]["state"], "stale")

    async def test_a_checkout_answers_the_refusal_inside_the_digest_cache_window(self) -> None:
        """An editable checkout carries no dispatch reading, and its cache still says current."""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with _checkout_after_a_source_change(root) as (checkout_build, installed):
                server = _server(root)

                def reader() -> dict[str, Any]:
                    raise ImportError(_IMPORT_FAILURE)

                server.add_tool(reader, name="knowledge_read")
                with (
                    patch("agents_remember.mcp.server.build_currentness", return_value=None),
                    patch(
                        "agents_remember.serving.build_info.process_serving_build",
                        return_value=checkout_build,
                    ),
                    patch("agents_remember.mcp.server.server_startup.start_after_discovery"),
                ):
                    result = await server.call_tool("knowledge_read", {})
        self.assertFalse(_direct_answer(result).is_error)
        answer = _answer(result)
        _assert_import_refusal(
            self,
            answer,
            loaded=str(checkout_build.source_digest),
            installed=installed,
            reason="FILE_GONE_REASON",
        )
        self.assertEqual(answer["buildCurrentness"]["mode"], "checkout")

    async def test_a_current_or_unknown_reading_re_raises_the_failure_unmodified(self) -> None:
        for installed, state in (("a" * 64, "current"), (None, "unknown")):  # digest, reading
            for failure_factory, failure_name in (
                (_import_failure, "ImportError"),
                (_missing_builder_failure, "LazyToolLookupError"),
            ):
                with (
                    self.subTest(reading=state, failure=failure_name),
                    TemporaryDirectory() as directory,
                ):
                    root = Path(directory)
                    package = root / "package"
                    package.mkdir()
                    (package / "__init__.py").write_text("VALUE = 'A'\n")
                    build = ServingBuild(
                        version="0",
                        commit=None,
                        booted_at="2026-12-05T00:00:00Z",
                        source_digest="a" * 64,
                        package_root=str(package),
                    )
                    server = _server(root)
                    failure = failure_factory()
                    server.add_tool(_raising_reader(failure), name="knowledge_read")
                    with (
                        patch("agents_remember.mcp.server.build_currentness", return_value=None),
                        patch(
                            "agents_remember.serving.build_info.process_serving_build",
                            return_value=build,
                        ),
                        patch(
                            "agents_remember.serving.build_info.runtime_source_digest",
                            return_value=installed,
                        ),
                        patch("agents_remember.mcp.server.server_startup.start_after_discovery"),
                        self.assertRaises(ToolError) as raised,
                    ):
                        await server.call_tool("knowledge_read", {})
                    # The same failure object leaves dispatch: nothing was reinterpreted.
                    self.assertIs(raised.exception.__cause__, failure)

    async def test_an_unrelated_attribute_error_re_raises_on_a_stale_build(self) -> None:
        with TemporaryDirectory() as directory:
            server = _server(Path(directory))

            def reader() -> dict[str, Any]:
                raise AttributeError("a runtime lookup failed inside the handler")

            server.add_tool(reader, name="knowledge_read")
            with (
                patch("agents_remember.mcp.server.build_currentness", return_value=_STALE),
                patch("agents_remember.mcp.server.server_startup.start_after_discovery"),
                self.assertRaises(ToolError) as raised,
            ):
                await server.call_tool("knowledge_read", {})
        self.assertIn("a runtime lookup failed inside the handler", str(raised.exception))

    async def test_a_call_survives_a_stale_heap_diag_import_in_its_cleanup(self) -> None:
        """The post-call arena trim is best-effort; a moved heap module must not mask the answer."""
        with TemporaryDirectory() as directory:
            server = _server(Path(directory))

            def read() -> dict[str, Any]:
                return {"ok": True, "answer": "kept"}

            server.add_tool(read, name="server_info")
            with (
                patch("agents_remember.mcp.server.build_currentness", return_value=None),
                patch("agents_remember.mcp.server.server_startup.start_after_discovery"),
                _absent(serving_package, "heap_diag"),
                patch.dict(sys.modules, {"agents_remember.serving.heap_diag": None}),
            ):
                result = await server.call_tool("server_info", {})
        answer = _answer(result)
        self.assertTrue(answer["ok"])
        self.assertEqual(answer["answer"], "kept")

    async def test_a_mutating_handler_that_started_on_a_stale_build_warns_before_retrying(
        self,
    ) -> None:
        """A mutating handler imports builders after side effects, so a blind retry is unsafe."""
        for handler_kind in ("sync", "async"):
            for way, guidance in (
                (serving_way.ServingWay(), "Restart or reconnect this MCP server"),
                (
                    serving_way.ServingWay(serving_way.SEAT_SERVER),
                    "Reconnect the tool server in this thread, or reload the seat",
                ),
            ):
                with (
                    self.subTest(handler=handler_kind, way=way.way),
                    TemporaryDirectory() as directory,
                ):
                    entered: list[str] = []
                    server = _server(Path(directory))
                    _add_failing_role_start(server, handler_kind, entered)
                    with (
                        patch("agents_remember.mcp.server.build_currentness", return_value=_STALE),
                        patch("agents_remember.mcp.server.server_startup.start_after_discovery"),
                        patch.object(serving_way, "_declared", way),
                    ):
                        result = await server.call_tool("role_start", {})
                    self.assertEqual(entered, ["entered"])
                    self.assertFalse(_direct_answer(result).is_error)
                    answer = _answer(result)
                    _assert_mutating_import_refusal(
                        self,
                        answer,
                        loaded="a" * 64,
                        installed="b" * 64,
                        reason="FILE_GONE_REASON",
                    )
                    self.assertIn(guidance, answer["error"])

    async def test_a_mutating_handler_that_started_on_a_changed_checkout_warns_before_retrying(
        self,
    ) -> None:
        """The same warning answers on an editable checkout, whose call carries no reading."""
        for handler_kind in ("sync", "async"):
            with self.subTest(handler=handler_kind), TemporaryDirectory() as directory:
                root = Path(directory)
                with _checkout_after_a_source_change(root) as (checkout_build, installed):
                    entered: list[str] = []
                    server = _server(root)
                    _add_failing_role_start(server, handler_kind, entered)
                    with (
                        patch("agents_remember.mcp.server.build_currentness", return_value=None),
                        patch(
                            "agents_remember.serving.build_info.process_serving_build",
                            return_value=checkout_build,
                        ),
                        patch("agents_remember.mcp.server.server_startup.start_after_discovery"),
                    ):
                        result = await server.call_tool("role_start", {})
                self.assertEqual(entered, ["entered"])
                self.assertFalse(_direct_answer(result).is_error)
                answer = _answer(result)
                _assert_mutating_import_refusal(
                    self,
                    answer,
                    loaded=str(checkout_build.source_digest),
                    installed=installed,
                    reason="FILE_GONE_REASON",
                )
                self.assertEqual(answer["buildCurrentness"]["mode"], "checkout")

    async def test_a_lazy_lookup_miss_on_a_mutating_tool_still_says_nothing_changed(self) -> None:
        """A lazy builder lookup miss itself proves nothing ran after the load failed."""
        with TemporaryDirectory() as directory:
            entered: list[str] = []
            server = _server(Path(directory))

            def role_start() -> dict[str, Any]:
                entered.append("entered")
                raise _missing_builder_failure()

            server.add_tool(role_start, name="role_start")
            with (
                patch("agents_remember.mcp.server.build_currentness", return_value=_STALE),
                patch("agents_remember.mcp.server.server_startup.start_after_discovery"),
            ):
                result = await server.call_tool("role_start", {})
        self.assertEqual(entered, ["entered"])
        self.assertFalse(_direct_answer(result).is_error)
        answer = _answer(result)
        _assert_import_refusal(
            self,
            answer,
            loaded="a" * 64,
            installed="b" * 64,
            reason="not_a_payload_builder_any_module_carries",
        )
        self.assertIn("LazyToolLookupError", answer["error"])
