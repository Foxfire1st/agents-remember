"""One native exit subscription, feeding the dashboard's existing change pacer."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from agents_remember.errors import HostRuntimeFailure
from agents_remember.models.host.port import HostExitHandle
from agents_remember.serving.background_accounting import (
    OWNER_PROJECTION,
    BackgroundLedger,
    offload,
)

logger = logging.getLogger(__name__)

#: Open the configured host's exit handle: its process proved before and after the handle is
#: taken, or ``None`` when no proved host runs.
type ExitHandleOpener = Callable[[], HostExitHandle | None]


class HostSupervisorSubscription:
    """At most one exit handle/loop reader; shutdown or exit always releases it."""

    def __init__(self) -> None:
        self._handle: HostExitHandle | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._started = False

    @property
    def armed(self) -> bool:
        return self._handle is not None

    @property
    def started(self) -> bool:
        return self._started

    async def refresh(
        self,
        open_handle: ExitHandleOpener | None,
        changed: Callable[[], None],
        ledger: BackgroundLedger | None,
    ) -> None:
        self._started = True
        opened: list[HostExitHandle] = []

        def open_current() -> None:
            if open_handle is not None:
                handle = open_handle()
                if handle is not None:
                    opened.append(handle)

        try:
            await offload(OWNER_PROJECTION, ledger, open_current)
            self.close()
            if opened:
                handle = opened[0]
                self._loop = asyncio.get_running_loop()
                self._loop.add_reader(handle.fileno(), self._exited, handle, changed)
                self._handle = handle
        except (OSError, HostRuntimeFailure, NotImplementedError, AttributeError) as error:
            self.close()
            logger.warning(
                "Host activity is unknown: cannot subscribe to its supervisor: %s", error
            )
        except BaseException:
            self.close()
            raise
        finally:
            for handle in opened:
                if handle is not self._handle:
                    handle.close()

    def _exited(self, handle: HostExitHandle, changed: Callable[[], None]) -> None:
        if self._handle is not handle:
            return
        self.close()
        changed()

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            if self._loop is not None:
                self._loop.remove_reader(handle.fileno())
            handle.close()
