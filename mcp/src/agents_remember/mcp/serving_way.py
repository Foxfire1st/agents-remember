"""How this process serves the harness that talks to it.

A harness always sees a stdio tool server. Behind it is one of three:

- ``own server``: a full server on its own standard streams, started by a harness or by hand;
- ``seat server``: the one server of a seat, which every thread of the seat reaches through a
  forwarder and a session on the seat's socket;
- ``fallback``: a forwarder that found no seat server and became a full server on its own streams.

The process declares its way once, before it serves; ``server_info`` and the list of running
servers report it.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass

from agents_remember.models.core import (
    ROLE_FALLBACK,
    ROLE_OWN_SERVER,
    ROLE_SEAT_SERVER,
    ServingWayName,
    ServingWayPayload,
)

OWN_SERVER: ServingWayName = "own server"
SEAT_SERVER: ServingWayName = "seat server"
FALLBACK: ServingWayName = "fallback"

# The role under which each way stands in the list of running servers.
REGISTRY_ROLES: dict[ServingWayName, str] = {
    OWN_SERVER: ROLE_OWN_SERVER,
    SEAT_SERVER: ROLE_SEAT_SERVER,
    FALLBACK: ROLE_FALLBACK,
}
REASON_CHARACTERS = 400


@dataclass(frozen=True)
class ServingWay:
    way: ServingWayName = OWN_SERVER
    # Why a forwarder fell back; none for the other ways.
    reason: str | None = None
    # A seat server's socket and its count of open sessions.
    socket: str | None = None
    sessions: Callable[[], int] | None = None


_declared = ServingWay()


def declare_serving_way(way: ServingWay) -> None:
    global _declared  # noqa: PLW0603 - one way of serving per process
    _declared = way


def declared_serving_way() -> ServingWay:
    return _declared


def registry_role() -> str:
    """The role of this process in the list of running servers."""

    return REGISTRY_ROLES[_declared.way]


def serving_way_payload() -> ServingWayPayload:
    """What ``server_info`` says about the process that answers it."""

    way = _declared
    return ServingWayPayload(
        way=way.way,
        pid=os.getpid(),
        reason=way.reason,
        socket=way.socket,
        sessions=way.sessions() if way.sessions is not None else None,
    )
