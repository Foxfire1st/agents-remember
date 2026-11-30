"""The amended free-seat start contract.

The dashboard's role launcher starts Bootstrap; a tool server without an AR role binding is
refused with a dashboard pointer. The old unbound free-seat delivery, override and discovery
tests asserted the removed ``role_start`` path and were deleted for the amended F4 contract; the
Worker report names each removed test. This module keeps the refusal on the registered tool
boundary.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, cast

from agents_remember.application.tool_answer_log import tool_call_context
from agents_remember.mcp.registration.role_agents import register_role_agent_tools
from mcp.server.mcpserver import MCPServer
from paseo_role_tools_test_support import RoleToolsTestCase

from mcp import types as mcp_types


class UnboundBootstrapStartTests(RoleToolsTestCase):
    def test_an_unbound_bootstrap_start_refuses_with_the_dashboard_pointer(self) -> None:
        arguments = {"role": "bootstrap", "request_id": str(uuid.uuid4())}

        async def invoke() -> dict[str, Any]:
            server = MCPServer("unbound-bootstrap-test")
            register_role_agent_tools(server, self.config)
            with tool_call_context("role_start", arguments, config=self.config):
                result = await server.call_tool("role_start", arguments)
            assert isinstance(result, mcp_types.CallToolResult)
            return cast(dict[str, Any], result.structured_content)

        answer = asyncio.run(invoke())

        self.assertEqual(
            (answer["ok"], answer["status"], answer["refusal"]),
            (False, "refused", "caller-has-no-binding"),
        )
        self.assertIn("dashboard", answer["nextAction"])
        self.assertEqual(self.runtime.launch_calls(), [])
        self.assertEqual(self.receipt_files(), [])
