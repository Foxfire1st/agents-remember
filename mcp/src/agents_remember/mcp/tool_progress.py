"""Bridge a tool call's phases onto MCP progress notifications.

The public MCP ``Context.report_progress`` route is a documented no-op when the caller sent
no ``progressToken``, so this module needs no private SDK state: every scheduled message is
best-effort, and a call without a token sends nothing. A synchronous handler runs in a worker
thread, so the sender only schedules work on the owning event loop; one consumer assigns
monotonic counters and sends in arrival order, and a periodic heartbeat carries the phase the
call is in. Teardown cancels and drains the heartbeat and the consumer before the request memo
scope exits and the allocator trim runs.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from anyio import CancelScope

from agents_remember.application import tool_progress as call_progress

# A long call reports its phase this often while it runs, so a harness that resets its
# tool-call timer on notifications/progress keeps the call alive without any extra traffic
# when the client supplied no progress token.
PROGRESS_HEARTBEAT_SECONDS = 10.0
# Progress is best-effort: teardown never waits indefinitely for a slow transport.
PROGRESS_FLUSH_SECONDS = 2.0


class _ToolProgressReporter:
    """One call's progress queue, consumer, and heartbeat."""

    def __init__(
        self,
        context: Any | None,
        loop: asyncio.AbstractEventLoop,
        progress: call_progress.CallProgress,
        heartbeat_seconds: float,
    ) -> None:
        self._context = context
        self._loop = loop
        self._progress = progress
        self._heartbeat_seconds = heartbeat_seconds
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._consumer: asyncio.Task[None] | None = None
        self._heartbeat: asyncio.Task[None] | None = None
        self._closed = False
        self._counter = 0
        self._thread_id = threading.get_ident()

    def start(self) -> None:
        self._consumer = asyncio.create_task(self._consume())
        if self._heartbeat_seconds > 0:
            self._heartbeat = asyncio.create_task(self._beat())

    def send(self, message: str) -> None:
        """Schedule one message from any thread; never raises into the caller."""
        if self._closed:
            return
        if threading.get_ident() == self._thread_id:
            # A phase announced on the loop thread is queued immediately, so it cannot be
            # overtaken by the teardown sentinel.
            self._queue.put_nowait(message)
            return
        try:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, message)
        except RuntimeError:
            # The owning loop closed while a late worker still announced a phase.
            return

    async def _consume(self) -> None:
        while True:
            message = await self._queue.get()
            try:
                if message is None:
                    return
                if self._context is None:
                    continue
                self._counter += 1
                await self._context.report_progress(self._counter, None, message)
            except Exception:
                # A transient delivery or cancellation failure never reaches the tool call.
                continue
            finally:
                self._queue.task_done()

    async def _beat(self) -> None:
        while True:
            await asyncio.sleep(self._heartbeat_seconds)
            phase = self._progress.current_phase()
            if not phase:
                self.send("running")
            elif phase.startswith("waiting for"):
                self.send(phase)
            else:
                self.send(f"running: {phase}")

    async def aclose(self) -> None:
        self._closed = True
        # Let any put scheduled by a worker before teardown land ahead of the sentinel.
        await asyncio.sleep(0)
        if self._heartbeat is not None:
            self._heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await self._heartbeat
            self._heartbeat = None
        consumer = self._consumer
        if consumer is None:
            return
        self._queue.put_nowait(None)
        try:
            await asyncio.wait_for(asyncio.shield(consumer), PROGRESS_FLUSH_SECONDS)
        except TimeoutError:
            consumer.cancel()
        except Exception:
            # A failed consumer is already finished; progress is best-effort.
            pass
        if not consumer.done():
            consumer.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(consumer, PROGRESS_FLUSH_SECONDS)
        self._consumer = None


@asynccontextmanager
async def tool_progress_scope(
    context: Any | None,
    *,
    progress: call_progress.CallProgress,
    heartbeat_seconds: float | None = None,
) -> AsyncIterator[None]:
    """Report this call's phases for its lifetime and drain them before returning."""
    reporter = _ToolProgressReporter(
        context,
        asyncio.get_running_loop(),
        progress,
        PROGRESS_HEARTBEAT_SECONDS if heartbeat_seconds is None else heartbeat_seconds,
    )
    reporter.start()
    token = call_progress.bind_progress_sender(reporter.send)
    try:
        yield
    finally:
        call_progress.reset_progress_sender(token)
        # Cancellation must not abandon the heartbeat or leave a consumer sending after the
        # request scope closes; the worker drained before it reached this boundary.
        with CancelScope(shield=True):
            await reporter.aclose()


__all__ = ["PROGRESS_HEARTBEAT_SECONDS", "tool_progress_scope"]
