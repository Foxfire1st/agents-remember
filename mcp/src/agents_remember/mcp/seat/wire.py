"""What a forwarder and a seat's server say to each other before the tool session starts.

A connection on the seat's socket opens with one line from each side, then carries the same
newline-delimited JSON-RPC frames as the stdio transport:

- the server's greeting, ``AR-SEAT-SERVER <json>``, names the protocol version, the build the
  server has loaded and its process id;
- the forwarder's answer, ``AR-SEAT-FORWARDER <json>``, names why this connection is opened.

A forwarder joins a server only when the protocol version and the build equal its own. A
connection the server closes before its greeting was never served: its forwarder has sent
nothing and looks for a server again.

Standard library only: the forwarder loads this file by its path.
"""

import json

PROTOCOL_VERSION = 1
GREETING_WORD = b"AR-SEAT-SERVER "
HELLO_WORD = b"AR-SEAT-FORWARDER "
# One line of either kind is far below this; a peer that sends more is not a seat server.
OPENING_LINE_LIMIT = 4096

# Why a forwarder opens a connection.
OPENED_AT_START = "start"
OPENED_AFTER_LOSS = "after-loss"

# JSON-RPC error codes of the answers a forwarder writes itself (the implementation-defined range).
ERROR_SERVER_RESTARTED = -32001
ERROR_SERVER_UNREACHABLE = -32002
ERROR_RELOAD_SEAT = -32003


def greeting(
    source_digest: str,
    pid: int,
    binding_info: dict[str, object] | None = None,
) -> bytes:
    """The server's first line on a connection."""

    body: dict[str, object] = {"protocol": PROTOCOL_VERSION, "digest": source_digest, "pid": pid}
    if binding_info is not None:
        body["bindingInfo"] = binding_info
    return GREETING_WORD + json.dumps(body, separators=(",", ":")).encode("ascii") + b"\n"


def hello(reason: str, lost_digest: str | None = None) -> bytes:
    """The forwarder's first line on a connection."""

    body: dict[str, object] = {"protocol": PROTOCOL_VERSION, "opened": reason}
    if lost_digest is not None:
        body["lostDigest"] = lost_digest
    return HELLO_WORD + json.dumps(body, separators=(",", ":")).encode("ascii") + b"\n"


def read_opening(line: bytes, word: bytes) -> dict[str, object] | None:
    """The fields of an opening line of the given kind, or ``None`` when it is not one."""

    if not line.startswith(word):
        return None
    try:
        body = json.loads(line[len(word) :])
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def error_answer(identity: object, code: int, message: str) -> bytes:
    """A JSON-RPC error answer to the request ``identity``, as one frame."""

    body = {"jsonrpc": "2.0", "id": identity, "error": {"code": code, "message": message}}
    return json.dumps(body, separators=(",", ":")).encode("utf-8") + b"\n"


def restarted_message() -> str:
    return (
        "The seat's tool server was lost and has been restarted. This call's outcome is not "
        "known: it may have run. Check the result before you call again."
    )


def lost_message(cause: str) -> str:
    return (
        f"The seat's tool server was lost and could not be restarted ({cause}). This call's "
        "outcome is not known: it may have run. Call again to retry."
    )


def other_build_message(source_digest: str) -> str:
    return (
        f"The seat's tool server was lost and restarted on another build ({source_digest}). "
        "This call's outcome is not known: it may have run. The tools may have changed."
    )


def unreachable_message(cause: str) -> str:
    return (
        f"The seat's tool server is not reachable and could not be started ({cause}). "
        "This call was not sent. Call again to retry."
    )


def reload_message(cause: str) -> str:
    return (
        f"The seat's tool server now runs a build this thread cannot talk to ({cause}). "
        "This call was not sent. Reload the seat to reach its tools again."
    )
