# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements. See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership. The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License. You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied. See the License for the
# specific language governing permissions and limitations
# under the License.

"""Async helpers: tasks ended after a grace period, tasks behind a body, latest values, watches shared, and subscriptions kept up."""

import asyncio
import copy
import logging
import math
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Collection, Hashable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, Generic, TypeVar, cast

import anyio
import attrs
from anyio.abc import TaskGroup, TaskStatus

from .backoff import backoff

__all__ = [
    "KeptContexts",
    "Latest",
    "SharedWatches",
    "close_then_abort",
    "copy_error",
    "create_background_task_group",
    "follow",
    "join_shielded",
    "join_shutdown",
    "map_limited",
    "release_scope",
    "release_shield",
    "wait_then_cancel",
]

E = TypeVar("E", bound=BaseException)
K = TypeVar("K", bound=Hashable)
T = TypeVar("T")

_logger = logging.getLogger(__name__)

# Seconds that what is cancelled gets to release what it holds, waiting on no peer.
_RELEASE_TIMEOUT = 1.0
# Seconds a closing connection waits for the peer to read what was written.
_CLOSE_GRACE = 1.0


def release_scope(graceful: float) -> anyio.CancelScope:
    """Return the scope of a release that waits on a peer, such as unsubscribing or closing a session.

    Unless the caller is cancelled, the release may take ``graceful`` seconds
    and its caller's cancellation cuts it short. A cancelled caller stops at
    once, so the release then gets only a short, shielded moment.
    """
    if anyio.current_effective_deadline() == -math.inf:
        return release_shield()
    return anyio.move_on_after(graceful)


def release_shield() -> anyio.CancelScope:
    """Return the shielded scope of a moment in which what is cancelled releases what it holds, waiting on no peer.

    Aborting sockets and cancelling tasks take it, as they need no answer.
    """
    return anyio.move_on_after(_RELEASE_TIMEOUT, shield=True)


async def close_then_abort(
    wait_closed: Callable[[], Awaitable[object]], closed: Callable[[], bool], abort: Callable[[], None]
) -> None:
    """Wait a moment for a close already begun to finish, then abort what is still open.

    A cancelled wait aborts at once. The abort is awaited under a
    `release_shield`.
    """
    try:
        with anyio.move_on_after(_CLOSE_GRACE):
            await wait_closed()
    finally:
        if not closed():
            abort()
            with release_shield():
                await wait_closed()


async def join_shielded(task: asyncio.Task[None]) -> None:
    """Wait until ``task`` finishes even when the caller is cancelled, then raise that cancellation or its error.

    AnyIO cancellation stays out while waiting, and `asyncio.Task.cancel` on the
    caller is held until ``task`` is done; ``task`` itself is never cancelled.
    """
    cancelled = False
    with anyio.CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.wait((task,))
            except asyncio.CancelledError:
                cancelled = True

    if cancelled:
        raise asyncio.CancelledError
    task.result()


async def join_shutdown(shutdown: asyncio.Task[None], abort: Callable[[], Awaitable[object]]) -> None:
    """Wait for ``shutdown``, the one task that closes its owner, as each call that closes the owner does.

    A cancelled wait cancels the task and awaits ``abort``, which releases
    at once what is still open and waits for the task, before the
    cancellation is raised. Else the error of the task is raised, unless an
    earlier close cancelled it.
    """
    try:
        await asyncio.wait((shutdown,))
    except BaseException:
        shutdown.cancel()
        await abort()
        raise

    if not shutdown.cancelled():
        shutdown.result()


async def wait_then_cancel(tasks: Collection[asyncio.Future[Any]], grace: float) -> None:
    """Wait up to ``grace`` seconds for ``tasks`` to finish, then cancel the rest and wait as long again for them.

    Tasks that still run after that are logged and left running. Cancelling
    the wait cancels the tasks at once and waits up to a second for them.
    """
    if not tasks:
        return

    try:
        _, pending = await asyncio.wait(tasks, timeout=grace)
        if not pending:
            return

        # Out of grace: cancel what still runs, and give it as long again to end.
        for task in pending:
            task.cancel()
        _, stuck = await asyncio.wait(pending, timeout=grace)
    # The wait itself was cancelled: cancel every task and wait for them before raising.
    except BaseException:
        cancelled = [task for task in tuple(tasks) if task.cancel()]
        if cancelled:
            with release_shield():
                await asyncio.wait(cancelled)
        raise

    if stuck:
        _logger.warning("%d tasks kept running after being cancelled", len(stuck))


@asynccontextmanager
async def create_background_task_group() -> AsyncGenerator[TaskGroup]:
    """Open a task group for the background tasks of the body, as `anyio.create_task_group` does, except that when only the body fails its exception is raised alone, not in a group.

    A failure to start, such as that of a first subscription, so keeps its
    type. When tasks fail too, every exception stays in the group.
    """
    failure: Exception | None = None
    try:
        async with anyio.create_task_group() as task_group:
            try:
                yield task_group
            except Exception as error:
                failure = error
                raise
    except BaseExceptionGroup as group:
        if failure is None or group.exceptions != (failure,):
            raise
    else:
        return

    # Raised outside the handler, so that the group does not become the context of the exception it holds.
    raise failure


async def map_limited(names: Collection[str], start: Callable[[str], Awaitable[T]], limit: int) -> list[T]:
    """Start at most ``limit`` operations together and return their results in input order.

    The caller owns any resources opened, including the ones opened before
    a sibling failed. Keep a single failure's type for startup diagnostics.
    """
    if limit <= 1 or len(names) <= 1:
        return [await start(name) for name in names]
    pending = iter(enumerate(names))
    results: dict[int, T] = {}

    async def run() -> None:
        for index, name in pending:
            results[index] = await start(name)

    try:
        async with anyio.create_task_group() as tasks:
            for _ in range(min(limit, len(names))):
                tasks.start_soon(run)
    except ExceptionGroup as errors:
        if len(errors.exceptions) == 1:
            raise errors.exceptions[0] from None
        raise
    return [results[index] for index in range(len(names))]


class Latest(Generic[T]):
    """The latest of the values published in the event loop, which each iteration reads, skipping older ones.

    Every ``async for`` reads on its own, starting with the current value, if
    any. `close` ends every iteration once it has read the last value. It is
    not thread-safe: publish and close in the event loop; from another
    thread, go through ``anyio.from_thread.run_sync``.
    """

    def __init__(self) -> None:
        self._value: T | None = None
        self._version = 0
        self._closed = False
        self._error: BaseException | None = None
        self._changed = anyio.Event()

    @property
    def closed(self) -> bool:
        """Whether `close` has been called."""
        return self._closed

    @property
    def empty(self) -> bool:
        """Whether nothing has been published yet."""
        return self._version == 0

    def publish(self, value: T) -> None:
        """Make ``value`` the next one each iteration reads, replacing one not yet read; ignored once closed."""
        if self._closed:
            return

        self._value = value
        self._version += 1
        self._changed.set()
        self._changed = anyio.Event()

    def close(self, error: BaseException | None = None) -> None:
        """End every iteration after its last value, raising ``error`` if given."""
        if self._closed:
            return

        self._closed, self._error = True, error
        self._changed.set()

    def __aiter__(self) -> AsyncIterator[T]:
        return _LatestReader(self)


class _LatestReader(AsyncIterator[T]):
    """One iteration of a `Latest`; a cancelled wait for the next value leaves it able to read on, unlike a generator."""

    def __init__(self, latest: Latest[T]) -> None:
        self._latest = latest
        self._seen = 0

    async def __anext__(self) -> T:
        latest = self._latest
        while self._seen == latest._version:
            if latest._closed:
                if latest._error is not None:
                    raise latest._error
                raise StopAsyncIteration
            await latest._changed.wait()

        self._seen = latest._version
        # Something was published, so the value is set.
        return cast(T, latest._value)


async def follow(
    subscribe: Callable[[], AbstractAsyncContextManager[AsyncIterator[T]]],
    receive: Callable[[T], Awaitable[None]],
    name: str,
    *,
    retry_first: bool | Callable[[Exception], bool] = False,
    task_status: TaskStatus[None] = anyio.TASK_STATUS_IGNORED,
) -> None:
    """Hand ``receive`` each value of ``subscribe()`` until cancelled, subscribing again after a delay when it fails or ends.

    ``task_status`` starts with the first value. A failure before it is
    raised, unless ``retry_first`` is true or accepts the error,
    which starts ``task_status`` and tries
    again. Later failures are logged with ``name``, what is followed. A
    failure of ``receive`` counts as one of the subscription.
    """
    started = False
    delays = backoff()
    while True:
        try:
            async with subscribe() as values:
                async for value in values:
                    await receive(value)
                    # A value received resets the delay of the next retry.
                    delays = backoff()
                    if not started:
                        started = True
                        task_status.started()
            _logger.warning("Following %s ended; subscribing again", name)
        except Exception as error:
            if not started and not (retry_first(error) if callable(retry_first) else retry_first):
                raise
            _logger.warning("Following %s failed; subscribing again", name, exc_info=True)

        if not started:
            started = True
            task_status.started()
        await anyio.sleep(next(delays))


@attrs.define(kw_only=True, eq=False)
class _Watch(Generic[T]):
    latest: Latest[T] = attrs.field(factory=Latest)
    scope: anyio.CancelScope = attrs.field(factory=anyio.CancelScope)
    followers: int = 0


class SharedWatches(Generic[K, T]):
    """Runs one watch per key in ``task_group`` while it has followers, who share the values it publishes.

    ``watch`` follows a key and publishes its values until cancelled. A
    watch that fails before its first value fails the followers waiting
    for it. One that fails or ends after it breaks the contract of what it
    watches: that is logged, and the iterations of its followers end. Either
    way it is forgotten, so the next follower starts it again.
    """

    def __init__(self, task_group: TaskGroup, watch: Callable[[K, Latest[T]], Awaitable[None]]) -> None:
        self._task_group = task_group
        self._watch = watch
        self._watches: dict[K, _Watch[T]] = {}

    @asynccontextmanager
    async def follow(self, key: K) -> AsyncGenerator[AsyncIterator[T]]:
        """Follow the watch of ``key``, iterating its latest value first."""
        watch = self._watches.get(key)
        if watch is None:
            watch = self._watches[key] = _Watch()
            self._task_group.start_soon(self._run, key, watch)

        watch.followers += 1
        try:
            yield aiter(watch.latest)
        finally:
            watch.followers -= 1
            if not watch.followers:
                watch.scope.cancel()
                self._forget(key, watch)

    async def _run(self, key: K, watch: _Watch[T]) -> None:
        with watch.scope:
            try:
                await self._watch(key, watch.latest)
                error: Exception = RuntimeError(f"the watch of {key!r} ended")
            except Exception as failure:
                error = failure

            self._forget(key, watch)
            if watch.latest.empty:
                watch.latest.close(error)
                return

            _logger.error("The watch of %r stopped after its first value", key, exc_info=error)
            watch.latest.close()

    def _forget(self, key: K, watch: _Watch[T]) -> None:
        # A watch that has been replaced leaves its replacement alone.
        if self._watches.get(key) is watch:
            del self._watches[key]


class KeptContexts:
    """Async context managers kept entered, each in a task of ``task_group``, until released."""

    def __init__(self, task_group: TaskGroup) -> None:
        self._task_group = task_group

    async def keep(self, context: AbstractAsyncContextManager[None]) -> Callable[[], Awaitable[None]]:
        """Enter ``context`` in a task of its own, raising what entering raises, and return what exits it.

        The function returned exits the context, raising what exiting
        raises, and returns once it has exited.
        """
        keeper = _Keeper(context=context)
        await self._task_group.start(keeper.keep)
        return keeper.release


class _Keeper:
    """A context that a task enters and exits: what tells the task to exit it, and how exiting went."""

    def __init__(self, context: AbstractAsyncContextManager[None]) -> None:
        self.context = context
        self.released = anyio.Event()
        self.exited = anyio.Event()
        self.error: Exception | None = None

    async def keep(self, *, task_status: TaskStatus[None]) -> None:
        """Enter the context, and exit it once released."""
        try:
            async with self.context:
                task_status.started()
                await self.released.wait()
        except Exception as error:
            # Before it is entered, start raises what entering does.
            if not self.released.is_set():
                raise
            self.error = error
        finally:
            self.exited.set()

    async def release(self) -> None:
        """Exit the context, raising what exiting raises, and return once it has exited."""
        self.released.set()
        await self.exited.wait()
        if self.error is not None:
            raise self.error


def copy_error(error: E) -> E:
    """Return a copy of ``error`` for one of the callers that share it, or ``error`` itself if it cannot be copied.

    Each caller raises its own copy, so that the shared error gathers no traceback.
    """
    try:
        return copy.copy(error)
    except Exception:
        return error
