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

"""The connection and the watches of a configuration center that the followers of its entries share."""

import copy
import logging
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from typing import Self

import anyio
from anyio.abc import TaskGroup

from dubbo.extension import ExtensionError, Resource
from dubbo.url import URL
from dubbo.utils import Latest, SharedWatches, backoff

from .base import ConfigCenter, get_config_center

__all__ = ["ConfigWatches", "get_config_watches"]

_logger = logging.getLogger(__name__)


class ConfigWatches(Resource):
    """One attempt to connect the configuration center of ``url``, and one watch of each of its entries followed.

    The first request for the center connects it, and the requests made
    meanwhile wait for that attempt. While the center cannot be reached, it
    is connected again in the background after growing delays, and each
    request fails at once, so that what follows its entries waits for one
    attempt however many they are. The followers of an entry share one watch
    of it, which runs while it has any.

    Attributes:
        url: The URL of the configuration center.
    """

    def __init__(self, url: URL) -> None:
        self.url = url
        self._center: ConfigCenter | None = None
        # What the last attempt to connect raised.
        self._failure: Exception | None = None
        # Set once the first attempt to connect has ended.
        self._attempted: anyio.Event | None = None
        self._task_group: TaskGroup | None = None
        self._watches: SharedWatches[tuple[str, str], str | None] | None = None
        self._stack = AsyncExitStack()

    async def center(self) -> ConfigCenter:
        """Return the configuration center, connected.

        Raises:
            ExtensionError: No implementation has the scheme of the URL.
            Exception: Any error of its client while it cannot be reached.
            RuntimeError: The watches are closed.
        """
        if self._task_group is None:
            raise RuntimeError("the watches of the configuration center are closed")

        # 1. The first request starts connecting; every request waits for the first attempt.
        if self._attempted is None:
            self._attempted = anyio.Event()
            self._task_group.start_soon(self._connect, self._attempted)
        await self._attempted.wait()

        # 2. Unreachable: each request raises its own copy, so that the shared error gathers no traceback.
        failure = self._failure
        if self._center is None and failure is not None:
            try:
                raised = copy.copy(failure)
            except Exception:
                raised = failure
            raise raised from failure.__cause__
        assert self._center is not None
        return self._center

    def follow(self, key: str, *, group: str) -> AbstractAsyncContextManager[AsyncIterator[str | None]]:
        """Follow the text under ``key`` in ``group`` until the context exits, as `ConfigCenter.watch` yields it.

        The iterator starts with the latest text. It raises what the center
        or the watch raised when the first text cannot be read, and ends
        when the watch does after it.

        Raises:
            RuntimeError: The watches are closed.
        """
        if self._watches is None:
            raise RuntimeError("the watches of the configuration center are closed")
        return self._watches.follow((key, group))

    async def aclose(self) -> None:
        self._task_group = self._watches = None
        await self._stack.aclose()

    async def __aenter__(self) -> Self:
        async with AsyncExitStack() as stack:
            task_group = self._task_group = await stack.enter_async_context(anyio.create_task_group())
            stack.callback(task_group.cancel_scope.cancel)
            self._watches = SharedWatches(task_group, self._watch)
            self._stack = stack.pop_all()

        return self

    async def _connect(self, attempted: anyio.Event) -> None:
        """Connect the center, again after each delay while it cannot be reached."""
        for delay in backoff():
            try:
                self._center = await get_config_center(self.url)
            except ExtensionError as error:
                # No implementation: there is nothing to try again.
                self._failure = error
            except Exception as error:
                # The first failure is raised to the requests waiting; the later ones are only tried again.
                if attempted.is_set():
                    _logger.debug("Cannot reach the configuration center %s", self.url, exc_info=True)
                self._failure = error
                attempted.set()
                await anyio.sleep(delay)
                continue

            if attempted.is_set():
                _logger.info("The configuration center %s is reached again", self.url)
            attempted.set()
            return

    async def _watch(self, entry: tuple[str, str], latest: Latest[str | None]) -> None:
        key, group = entry
        center = await self.center()
        async with center.watch(key, group=group) as texts:
            async for text in texts:
                latest.publish(text)


async def get_config_watches(url: URL) -> ConfigWatches:
    """Return the watches of the configuration center ``url`` names, the same for the same URL in its application.

    The application of ``url.scope`` opens them on first use and closes
    them when it stops.

    Raises:
        RuntimeError: ``url`` belongs to no running application.
    """
    return await url.scope.share((ConfigWatches, url), lambda: ConfigWatches(url))
