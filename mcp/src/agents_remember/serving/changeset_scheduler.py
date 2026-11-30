"""Dedicated change-set workers with bounded admission and removable pending work."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import Response

from agents_remember.kernel.git_command import cancellable_git_commands

DISCONNECT_POLL_SECONDS = 0.05


class _Admission:
    """A slot belongs to a physical job until withdrawal or worker completion."""

    def __init__(self, reads: _BoundedReads) -> None:
        self._reads = reads
        self._released = False
        self._lock = threading.Lock()

    def release(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
        self._reads.release()


class _BoundedReads:
    """Bound running plus pending jobs; queued jobs can be withdrawn immediately.

    ThreadPoolExecutor cannot remove its canceled work items. Releasing admission
    while leaving those items queued would let abandoned requests grow the queue.
    The condition protects only this family's queue and admission counter.
    """

    def __init__(self, *, threads: int, pending: int, name: str) -> None:
        self._queue: deque[_Work] = deque()
        self._condition = threading.Condition()
        self._closed = False
        self._limit = threads + pending
        self._admitted = 0
        self._active: set[_Work] = set()
        self._threads: list[threading.Thread] = []
        for index in range(threads):
            thread = threading.Thread(target=self._run, name=f"{name}-{index}", daemon=True)
            self._threads.append(thread)
            thread.start()

    def try_admit(self) -> _Admission | None:
        with self._condition:
            if self._closed or self._admitted >= self._limit:
                return None
            self._admitted += 1
            return _Admission(self)

    def release(self) -> None:
        with self._condition:
            self._admitted -= 1

    def submit(self, work: _Work) -> None:
        with self._condition:
            self._queue.append(work)
            self._condition.notify()

    def reclaim(self, work: _Work) -> bool:
        with self._condition:
            try:
                self._queue.remove(work)
            except ValueError:
                return False
            return True

    def queued(self) -> int:
        with self._condition:
            return len(self._queue)

    def shutdown(self) -> None:
        """Cancel queued and running work, then wait for every worker to leave.

        Cancellation is set before joining so a read blocked in Git can abort through
        ``cancellable_git_commands`` instead of holding shutdown open. Repeated calls are
        idempotent: the pool is closed once, queued admissions are released once, and
        each worker is joined again only after it has already exited.
        """

        with self._condition:
            if not self._closed:
                self._closed = True
                while self._queue:
                    work = self._queue.popleft()
                    work.cancellation.set()
                    work.admission.release()
                    work.deliver(work.future.cancel)
                for work in tuple(self._active):
                    work.cancellation.set()
                self._condition.notify_all()
            threads = tuple(self._threads)
        current = threading.current_thread()
        for thread in threads:
            if thread is not current:
                thread.join()

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._queue and not self._closed:
                    self._condition.wait()
                if self._closed:
                    return
                work = self._queue.popleft()
                self._active.add(work)
            try:
                work.run()
            finally:
                with self._condition:
                    self._active.discard(work)
                del work


class _Work:
    """One copied request context and its eventual response, owned by one slot."""

    def __init__(self, admission: _Admission, produce: Callable[[threading.Event], Response]):
        self.admission = admission
        self.produce = produce
        self.context = contextvars.copy_context()
        self.cancellation = threading.Event()
        self.loop = asyncio.get_running_loop()
        self.future: asyncio.Future[Response] = self.loop.create_future()

    def run(self) -> None:
        try:
            if not self.cancellation.is_set():
                response = self.context.run(self._produce)
                self.deliver(lambda: self.settle(response))
        except BaseException as error:
            self.deliver(lambda error=error: self.settle(error))
        finally:
            # A running producer may still be unwinding after its client leaves.
            # It keeps its slot until it physically ends, bounding all retained work.
            self.admission.release()

    def _produce(self) -> Response:
        with cancellable_git_commands(self.cancellation):
            return self.produce(self.cancellation)

    def deliver(self, callback: Callable[[], object]) -> None:
        try:
            self.loop.call_soon_threadsafe(callback)
        except RuntimeError:
            # An abandoned request can close its loop before its worker ends.
            return

    def settle(self, value: Response | BaseException) -> None:
        if not self.future.done():
            if isinstance(value, BaseException):
                self.future.set_exception(value)
            else:
                self.future.set_result(value)

    def abandon(self, reads: _BoundedReads) -> None:
        self.cancellation.set()
        if reads.reclaim(self):
            self.admission.release()
        self.future.cancel()


async def _read_off_the_loop(
    request: Request,
    reads: _BoundedReads,
    produce: Callable[[threading.Event], Response],
) -> Response:
    admission = reads.try_admit()
    if admission is None:
        return Response(status_code=503, headers={"Retry-After": "1"})
    work = _Work(admission, produce)
    reads.submit(work)
    return await _await_connected(request, work.future, lambda: work.abandon(reads))


async def _await_connected[T](
    request: Request, future: asyncio.Future[T], abandon: Callable[[], object]
) -> T | Response:
    """The route family's one disconnect poll, for native or shared async work."""
    try:
        while not future.done():
            await asyncio.wait((future,), timeout=DISCONNECT_POLL_SECONDS)
            if await request.is_disconnected():
                abandon()
                return Response(status_code=499)
        return await future
    except asyncio.CancelledError:
        abandon()
        raise


async def read_async[T](request: Request, produce: Callable[[], Awaitable[T]]) -> T | Response:
    """Keep a shared preparation wait under the same disconnect/cancellation rule.

    The service owns native admission. This wrapper owns only this caller's async
    claim; canceling it cannot cancel another request's claim on the same job.
    """
    task = asyncio.ensure_future(produce())
    try:
        return await _await_connected(request, task, task.cancel)
    finally:
        if not task.done():
            task.cancel()
        drain = asyncio.gather(task, return_exceptions=True)
        cancelled = False
        while not drain.done():
            try:
                await asyncio.shield(drain)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError


def install_changeset_shutdown(app: FastAPI) -> None:
    """Make the route family's pool close with the app, not only with GC timing.

    The weakref finalizer remains the fallback for an app that is never entered as a
    lifespan context. A served app gets this deterministic teardown: the existing
    lifespan is entered first, and the pool is shut down after its owner has exited.
    """

    reads = getattr(app.state, "changeset_reads", None)
    if reads is None:
        return
    previous = app.router.lifespan_context

    # Forwards whichever state the wrapped lifespan yields; Starlette admits a state mapping or None.
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[Any]:
        try:
            async with previous(app) as state:
                yield state
        finally:
            reads.shutdown()

    app.router.lifespan_context = lifespan
