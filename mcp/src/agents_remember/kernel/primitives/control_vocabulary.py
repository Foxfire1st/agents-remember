"""The control vocabulary shared by the product's role-execution and bridge seams.

These are the spellings a receipt, a held store, a report log and a provider-limit hold carry on
disk and across the bridge. They are defined once here because the tiers that write them
(``cli``), read them (``application``, ``canvas``, ``serving``) and type them on the wire must
agree on the same bytes. A tier may import this module; this module imports nothing internal.
"""

from __future__ import annotations

from typing import Final

#: Where a task's role-execution receipts live, under its ``notes/reports`` folder.
EXECUTIONS_DIRECTORY: Final = "paseo-native-executions"
#: The schema name every execution receipt of this line carries.
RECEIPT_SCHEMA: Final = "ar-role-execution/v1"
#: The held-message store's schema name.
HELD_STORE_SCHEMA: Final = "ar-held-messages/v1"
#: The reason a hold names when the provider limit is what waits.
PROVIDER_LIMIT_REASON: Final = "provider-limit"
#: The bridge's own three outcomes, as a caller classifies a failed call.
BRIDGE_TIMEOUT: Final = "paseo_bridge_timeout"
BRIDGE_REFUSED: Final = "paseo_call_failed"
SEND_OUTCOME_UNKNOWN: Final = "paseo_send_outcome_unknown"
#: The remaining codes of a failed host call that callers compare: no host is configured, its
#: daemon or bridge cannot be reached, its reply cannot be read, a created agent lost its first
#: message for good, and a replayed start names an agent the host no longer has.
HOST_NOT_CONFIGURED: Final = "paseo_runtime_not_configured"
DAEMON_UNREACHABLE: Final = "paseo_daemon_unreachable"
BRIDGE_UNAVAILABLE: Final = "paseo_bridge_unavailable"
BRIDGE_INVALID_REPLY: Final = "paseo_bridge_invalid_reply"
AGENT_WITHOUT_MESSAGE_LOST: Final = "paseo_agent_without_message_lost"
REPLAY_AGENT_MISSING: Final = "paseo_agent_missing_for_replay"
#: The host refused to archive a seat.
ARCHIVE_REFUSED: Final = "paseo_archive_refused"

__all__ = [
    "AGENT_WITHOUT_MESSAGE_LOST",
    "ARCHIVE_REFUSED",
    "BRIDGE_INVALID_REPLY",
    "BRIDGE_REFUSED",
    "BRIDGE_TIMEOUT",
    "BRIDGE_UNAVAILABLE",
    "DAEMON_UNREACHABLE",
    "EXECUTIONS_DIRECTORY",
    "HELD_STORE_SCHEMA",
    "HOST_NOT_CONFIGURED",
    "PROVIDER_LIMIT_REASON",
    "RECEIPT_SCHEMA",
    "REPLAY_AGENT_MISSING",
    "SEND_OUTCOME_UNKNOWN",
]
