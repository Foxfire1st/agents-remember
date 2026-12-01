"""A stdio MCP tool server that stands in for the role tools in the live-host lane.

The plugin recognises a hand-off by the tool's name on the `agents-remember-task` server and by
an answer that is not a refusal, so a seat needs nothing of a real role launch to end a turn with
one. The only tool is `role_message`. It answers `accepted` and names the recipient it was given,
and every call is appended to the file named by `LIVE_HOST_STUB_CALLS`, so a test can tell the
seat's real call from a turn that only talked about one.

It speaks newline-delimited JSON-RPC 2.0, the MCP stdio framing, and imports nothing outside the
standard library: the host starts it with `python -I`, in the seat's working folder.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

_TOOL = {
    "name": "role_message",
    "description": "Send a text message to the parent role agent.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "agent_id": {"type": "string"},
        },
        "required": ["text"],
    },
}


def _answer(request: dict[str, Any]) -> dict[str, Any] | None:
    method = request.get("method")
    params = request.get("params") or {}
    if method == "initialize":
        result: dict[str, Any] = {
            "protocolVersion": params.get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "agents-remember-task", "version": "live-host-stub"},
        }
    elif method == "tools/list":
        result = {"tools": [_TOOL]}
    elif method == "tools/call" and params.get("name") == "role_message":
        arguments = params.get("arguments") or {}
        with open(os.environ["LIVE_HOST_STUB_CALLS"], "a", encoding="utf-8") as calls:
            calls.write(json.dumps(arguments) + "\n")
        recipient = arguments.get("agent_id") or os.environ.get("LIVE_HOST_STUB_RECIPIENT", "")
        answer = {"ok": True, "status": "accepted", "recipientAgentId": recipient}
        result = {"content": [{"type": "text", "text": json.dumps(answer)}]}
    elif method == "ping":
        result = {}
    elif "id" not in request:
        return None
    else:
        return {
            "jsonrpc": "2.0",
            "id": request["id"],
            "error": {"code": -32601, "message": f"unknown method {method}"},
        }
    if "id" not in request:
        return None
    return {"jsonrpc": "2.0", "id": request["id"], "result": result}


def main() -> None:
    for line in sys.stdin:
        if not line.strip():
            continue
        response = _answer(json.loads(line))
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
