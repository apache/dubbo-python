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

"""Bounded recovery for registry notifications and unavailable centers."""

import logging
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from functools import partial
from typing import TypeVar

import anyio

from dubbo.constants import EMPTY_PROTECTION_TIMEOUT_KEY, ENABLE_EMPTY_PROTECTION_KEY
from dubbo.url import URL
from dubbo.utils import Latest, create_background_task_group, follow
from dubbo.utils.cache import Snapshot
from dubbo.utils.converters import boolean, positive_milliseconds
from dubbo.utils.json import dump_json, load_json

from .retry import deferred

__all__ = ["cached", "protected"]

_logger = logging.getLogger(__name__)
T = TypeVar("T")


@asynccontextmanager
async def protected(registry: URL, source: AsyncIterator[list[T]]) -> AsyncGenerator[AsyncIterator[list[T]]]:
    """Delay a raw empty notification after known providers, never an explicit removal or a filtered result."""
    if not registry.get_parameter(ENABLE_EMPTY_PROTECTION_KEY, boolean, False):
        yield source
        return

    grace = registry.get_parameter(EMPTY_PROTECTION_TIMEOUT_KEY, positive_milliseconds, 30.0)
    latest: Latest[list[T]] = Latest()
    holding = False
    pending: anyio.CancelScope | None = None

    async def expire(scope: anyio.CancelScope) -> None:
        nonlocal holding, pending
        with scope:
            await anyio.sleep(grace)
            holding, pending = False, None
            latest.publish([])

    async def receive() -> None:
        nonlocal holding, pending
        try:
            async for values in source:
                if not values and holding:
                    if pending is None:
                        pending = anyio.CancelScope()
                        tasks.start_soon(expire, pending)
                    continue
                if pending is not None:
                    pending.cancel()
                    pending = None
                holding = bool(values)
                latest.publish(values)
        except Exception as error:
            latest.close(error)
        else:
            latest.close()

    async with create_background_task_group() as tasks:
        tasks.start_soon(receive)
        try:
            yield aiter(latest)
        finally:
            tasks.cancel_scope.cancel()


@asynccontextmanager
async def cached(
    snapshot: Snapshot, subscribe: Callable[[], AbstractAsyncContextManager[AsyncIterator[list[URL]]]]
) -> AsyncGenerator[AsyncIterator[list[URL]]]:
    """Use a local snapshot only during an optional center's initial outage, until a live answer or expiry."""
    latest: Latest[list[URL]] = Latest()
    live = False

    async def receive(urls: list[URL]) -> None:
        nonlocal live
        live = True
        # Do not persist credentials or turn a masked token into a callable address.
        public = [str(url) for url in urls if not url.userinfo and str(url) == url.render_as_string(hide_secrets=False)]
        await snapshot.write(dump_json(public) if public else None)
        # A caller may close as soon as it receives an empty list. Invalidate the cache first.
        latest.publish(urls)

    async def expire(remaining: float) -> None:
        await anyio.sleep(remaining)
        if not live:
            latest.publish([])

    async with create_background_task_group() as tasks:
        await tasks.start(partial(follow, retry_first=deferred), subscribe, receive, "registry snapshots")
        if not live:
            entry = await snapshot.read()
            if entry is not None and not live:
                text, remaining = entry
                try:
                    urls = [URL.parse(item) for item in load_json(text)]
                except (TypeError, AttributeError, ValueError):
                    _logger.warning("Ignoring invalid registry snapshot in %s", snapshot.path)
                else:
                    latest.publish(urls)
                    tasks.start_soon(expire, remaining)
            if not live and latest.empty:
                latest.publish([])
        try:
            yield aiter(latest)
        finally:
            tasks.cancel_scope.cancel()
