"""Public-API session bridge for running multiple stream sessions on one ``MCPServer``.

``MCPServer`` in ``mcp`` 2.x exposes ``run_stdio_async`` only on process stdio, while the
low-level ``mcp.server.Server`` exposes ``run(read_stream, write_stream, init_options)`` for
arbitrary stream transports such as a seat server's Unix socket.  Building a public ``Server``
that delegates to an ``MCPServer``'s public methods and middleware lets a seat server run one
independent session per connection without touching private SDK attributes.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Iterable, Sequence
from functools import partial
from typing import Any

from mcp.server import Server
from mcp.server.context import ServerRequestContext
from mcp.server.extension import Extension
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import (
    ResourceError,
    ResourceNotFoundError,
    ToolError,
    UnexpectedResourceError,
    UnexpectedToolError,
)
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    BlobResourceContents,
    CallToolRequestParams,
    CallToolResult,
    GetPromptRequestParams,
    GetPromptResult,
    InputRequiredResult,
    ListPromptsResult,
    ListResourcesResult,
    ListResourceTemplatesResult,
    ListToolsResult,
    PaginatedRequestParams,
    ReadResourceRequestParams,
    ReadResourceResult,
    TextContent,
    TextResourceContents,
)
from pydantic import ValidationError

logger = logging.getLogger(__name__)


def _log_tool_error(name: str, exc: Exception) -> None:
    if isinstance(exc, ToolError) and not isinstance(exc, UnexpectedToolError):
        if isinstance(exc.__cause__, ValidationError):
            fields = sorted(
                {".".join(str(part) for part in err["loc"]) for err in exc.__cause__.errors()}
            )
            logger.info("Tool %r rejected arguments: %r", name, fields)
        else:
            logger.info("Tool %r failed: %r", name, str(exc))
        return
    logger.exception("Tool %r raised an unexpected exception", name)


def _resource_contents(
    uri: str, results: Iterable[ReadResourceContents]
) -> list[TextResourceContents | BlobResourceContents]:
    contents: list[TextResourceContents | BlobResourceContents] = []
    for item in results:
        if isinstance(item.content, bytes):
            contents.append(
                BlobResourceContents(
                    uri=uri,
                    blob=base64.b64encode(item.content).decode(),
                    mime_type=item.mime_type or "application/octet-stream",
                    _meta=item.meta,
                )
            )
        else:
            contents.append(
                TextResourceContents(
                    uri=uri,
                    text=item.content,
                    mime_type=item.mime_type or "text/plain",
                    _meta=item.meta,
                )
            )
    return contents


async def _on_list_tools(
    mcp_server: MCPServer[Any],
    _ctx: ServerRequestContext[Any],
    _params: PaginatedRequestParams | None,
) -> ListToolsResult:
    return ListToolsResult(tools=await mcp_server.list_tools())


async def _on_call_tool(
    mcp_server: MCPServer[Any],
    ctx: ServerRequestContext[Any],
    params: CallToolRequestParams,
) -> CallToolResult | InputRequiredResult:
    context = Context(request_context=ctx, mcp_server=mcp_server, input_params=params)
    try:
        return await mcp_server.call_tool(params.name, params.arguments or {}, context)
    except MCPError:
        raise
    except Exception as exc:
        _log_tool_error(params.name, exc)
        return CallToolResult(content=[TextContent(type="text", text=str(exc))], is_error=True)


async def _on_list_resources(
    mcp_server: MCPServer[Any],
    _ctx: ServerRequestContext[Any],
    _params: PaginatedRequestParams | None,
) -> ListResourcesResult:
    return ListResourcesResult(resources=await mcp_server.list_resources())


async def _on_list_resource_templates(
    mcp_server: MCPServer[Any],
    _ctx: ServerRequestContext[Any],
    _params: PaginatedRequestParams | None,
) -> ListResourceTemplatesResult:
    return ListResourceTemplatesResult(
        resource_templates=await mcp_server.list_resource_templates()
    )


async def _on_read_resource(
    mcp_server: MCPServer[Any],
    ctx: ServerRequestContext[Any],
    params: ReadResourceRequestParams,
) -> ReadResourceResult | InputRequiredResult:
    context = Context(request_context=ctx, mcp_server=mcp_server, input_params=params)
    try:
        results = await mcp_server.read_resource(params.uri, context)
    except ResourceError as err:
        if isinstance(err, UnexpectedResourceError):
            logger.exception("Resource %r raised an unexpected exception", str(params.uri))
        else:
            logger.info("Resource %r failed: %r", str(params.uri), str(err))
        code = INVALID_PARAMS if isinstance(err, ResourceNotFoundError) else INTERNAL_ERROR
        raise MCPError(code=code, message=str(err), data={"uri": str(params.uri)}) from err
    if isinstance(results, InputRequiredResult):
        return results
    return ReadResourceResult(contents=_resource_contents(params.uri, results))


async def _on_list_prompts(
    mcp_server: MCPServer[Any],
    _ctx: ServerRequestContext[Any],
    _params: PaginatedRequestParams | None,
) -> ListPromptsResult:
    return ListPromptsResult(prompts=await mcp_server.list_prompts())


async def _on_get_prompt(
    mcp_server: MCPServer[Any],
    ctx: ServerRequestContext[Any],
    params: GetPromptRequestParams,
) -> GetPromptResult | InputRequiredResult:
    context = Context(request_context=ctx, mcp_server=mcp_server, input_params=params)
    return await mcp_server.get_prompt(params.name, params.arguments, context)


def build_session_server(
    mcp_server: MCPServer[Any],
    *,
    extensions: Sequence[Extension] = (),
) -> Server[Any]:
    """Build a public ``mcp.server.Server`` delegating all MCP handlers to ``mcp_server``."""

    server: Server[Any] = Server(
        name=mcp_server.name,
        version=mcp_server.version,
        title=mcp_server.title,
        description=mcp_server.description,
        instructions=mcp_server.instructions,
        website_url=mcp_server.website_url,
        icons=mcp_server.icons,
        on_list_tools=partial(_on_list_tools, mcp_server),
        on_call_tool=partial(_on_call_tool, mcp_server),
        on_list_resources=partial(_on_list_resources, mcp_server),
        on_list_resource_templates=partial(_on_list_resource_templates, mcp_server),
        on_read_resource=partial(_on_read_resource, mcp_server),
        on_list_prompts=partial(_on_list_prompts, mcp_server),
        on_get_prompt=partial(_on_get_prompt, mcp_server),
    )
    server.middleware[:] = list(mcp_server.middleware)
    for extension in extensions:
        for method in extension.methods():
            server.add_request_handler(method.method, method.params_type, method.handler)
        server.extensions[extension.identifier] = extension.settings()
    return server


__all__ = ["build_session_server"]
