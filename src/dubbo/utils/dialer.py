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

"""The attempts of one client to connect to its peer."""

import asyncio
from collections.abc import Callable, Coroutine, Mapping
from contextlib import AbstractAsyncContextManager
from types import TracebackType
from typing import Any, Generic, Self, TypeVar

import anyio
from anyio.abc import TaskGroup, TaskStatus

from dubbo.constants import LAZY_KEY, RECONNECT_INTERVAL_KEY, RECONNECT_KEY

from .async_ import copy_error
from .backoff import backoff
from .converters import boolean, positive_milliseconds

__all__ = ["DialedResource", "Dialer"]

T = TypeVar("T")
R = TypeVar("R")

# Seconds between the attempts of a `DialedResource` after one fails.
_RESOURCE_RETRY_INTERVAL = 5.0


class Dialer(Generic[T]):
    """Connects one client to its peer: one attempt at a time, and again after a backoff once one fails or the connection is lost.

    ``connect`` opens a connection, bounded by the connect timeout, and
    returns it. An attempt belongs to the dialer, not to the callers waiting
    for it: one that stops waiting leaves it to the others, and only closing
    cancels it.

    The dialer is connected from an attempt that succeeds until the
    connection is lost, an attempt fails or it closes; before its first
    attempt succeeds, it is not.

    A ``lazy`` dialer makes no attempt until `connect` asks for one. Without
    ``reconnect``, it makes none in the background after a failure or a loss.
    ``interval`` replaces the backoff with a fixed wait in seconds. With
    ``fail_fast``, waiting for the retry after a failed attempt, `connect`
    raises a copy of that failure instead of starting an attempt.
    """

    def __init__(
        self,
        connect: Callable[[], Coroutine[Any, Any, T]],
        *,
        lazy: bool = False,
        reconnect: bool = True,
        interval: float | None = None,
        fail_fast: bool = False,
    ) -> None:
        self._lazy = lazy
        self._reconnect = reconnect
        self._interval = interval
        self._connect = connect
        self._fail_fast = fail_fast
        # What the last attempt raised, until one succeeds.
        self._failure: Exception | None = None
        self._attempt: asyncio.Task[T] | None = None
        self._retry: asyncio.TimerHandle | None = None
        self._delays = backoff()
        self._connected = False
        self._closed = False

    @classmethod
    def from_parameters(cls, connect: Callable[[], Coroutine[Any, Any, T]], parameters: Mapping[str, str]) -> Self:
        """Return a dialer set by the ``lazy``, ``reconnect`` and ``reconnect.interval`` URL parameters, periods in milliseconds.

        Raises:
            ValueError: A parameter has no valid value.
        """
        reconnect = parameters.get(RECONNECT_KEY, "true")
        interval = parameters.get(RECONNECT_INTERVAL_KEY)
        # Java's reconnect parameter may itself be a period in milliseconds.
        if reconnect.isdecimal() and reconnect != "0":
            interval = interval or reconnect
            reconnect = "true"
        return cls(
            connect,
            lazy=boolean(parameters.get(LAZY_KEY, "false")),
            reconnect=boolean(reconnect),
            interval=positive_milliseconds(interval) if interval is not None else None,
        )

    @property
    def lazy(self) -> bool:
        """Whether the first attempt is still waiting for a call."""
        return self._lazy and not self._closed

    @property
    def connected(self) -> bool:
        return self._connected

    def start(self) -> None:
        """Start an attempt in the background unless one is under way."""
        if self._attempt is None and not self._closed and not self._lazy:
            self._start()

    async def connect(self) -> T | None:
        """Return what the attempt under way connects, starting one at once if none is, even during a backoff unless ``fail_fast``.

        Returns ``None`` once the dialer is closed.

        Raises:
            Exception: A copy of what the attempt raised, or with
                ``fail_fast`` of what the last one raised while the retry waits.
        """
        if self._closed:
            return None

        self._lazy = False
        failure = self._failure
        if self._fail_fast and failure is not None and self._attempt is None and self._retry is not None:
            raise copy_error(failure) from failure.__cause__
        attempt = self._attempt or self._start()

        await asyncio.wait((attempt,))
        if attempt.cancelled():
            return None
        error = attempt.exception()
        if error is not None:
            raise copy_error(error) from error.__cause__
        return attempt.result()

    def lost(self) -> None:
        """Connect again after the next backoff, as the connection has been lost or an attempt failed.

        A loss while an attempt is under way leaves connecting again to that attempt.
        """
        if self._closed:
            return

        self._connected = False
        if self._attempt is not None or not self._reconnect or self._lazy:
            return
        if self._retry is not None:
            self._retry.cancel()
        self._retry = asyncio.get_running_loop().call_later(self._interval or next(self._delays), self._start)

    def close(self) -> None:
        """Stop for good: cancel the retry pending and the attempt under way."""
        self._closed, self._connected = True, False
        if self._retry is not None:
            self._retry.cancel()
        if self._attempt is not None:
            self._attempt.cancel()

    async def aclose(self) -> None:
        """Close, and wait for the attempt under way to end."""
        attempt = self._attempt
        self.close()
        if attempt is not None:
            await asyncio.wait((attempt,))

    def _start(self) -> asyncio.Task[T]:
        if self._retry is not None:
            self._retry.cancel()
            self._retry = None
        attempt = self._attempt = asyncio.get_running_loop().create_task(self._run())
        # An attempt nobody waits for fails quietly; the next one follows the backoff.
        attempt.add_done_callback(lambda attempt: attempt.cancelled() or attempt.exception())
        return attempt

    async def _run(self) -> T:
        # The attempt is over once the connection is returned, so that a loss reported from then on starts the next.
        try:
            connection = await self._connect()
        except Exception as error:
            self._attempt, self._failure = None, error
            self.lost()
            raise
        finally:
            self._attempt = None

        self._connected, self._failure = True, None
        self._delays = backoff()
        return connection


class DialedResource(Generic[R]):
    """Opens the resource ``open`` makes in the background, for its users to share once it is open.

    A client that stands for the resource subclasses it and runs each
    operation on what `opened` returns. Entering starts the first attempt
    and returns at once. `opened` returns the resource once open; until then
    it waits for the attempt under way, starting one when none is, and after
    a failed attempt it raises a copy of that failure until the next, which
    starts 5 seconds later. Each attempt enters the resource in a task of its
    own that exits it as this closes, so that a resource whose entering
    starts tasks is exited where it was entered. Closing cancels the attempt
    under way and closes the resource.
    """

    def __init__(self, open: Callable[[], AbstractAsyncContextManager[R]]) -> None:
        self._open = open
        self._dialer = Dialer(self._enter, interval=_RESOURCE_RETRY_INTERVAL, fail_fast=True)
        self._resource: R | None = None
        self._closing = anyio.Event()
        self._tasks: TaskGroup | None = None

    async def opened(self) -> R:
        """Return the resource, opening it first if it is not open.

        Raises:
            Exception: A copy of what the attempt that failed last raised.
            RuntimeError: This is closed.
        """
        resource = self._resource
        if resource is None:
            resource = await self._dialer.connect()
        if resource is None:
            raise RuntimeError("the resource is closed")
        return resource

    async def aclose(self) -> None:
        await self.__aexit__(None, None, None)

    async def __aenter__(self) -> Self:
        tasks = anyio.create_task_group()
        await tasks.__aenter__()
        self._tasks = tasks
        self._dialer.start()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        assert self._tasks is not None
        try:
            await self._dialer.aclose()
        finally:
            self._resource = None
            self._closing.set()
            await self._tasks.__aexit__(exc_type, exc, traceback)

    async def _enter(self) -> R:
        assert self._tasks is not None
        resource = self._resource = await self._tasks.start(self._hold)
        return resource

    async def _hold(self, *, task_status: TaskStatus[R]) -> None:
        async with self._open() as resource:
            task_status.started(resource)
            await self._closing.wait()
