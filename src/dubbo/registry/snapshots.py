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

from dubbo.constants import ENABLE_EMPTY_PROTECTION_KEY
from dubbo.url import URL
from dubbo.utils import Latest, create_background_task_group, follow
from dubbo.utils.cache import Snapshot
from dubbo.utils.converters import boolean
from dubbo.utils.json import dump_json, load_json

from .retry import deferred

__all__ = ["cached", "protected"]

_logger = logging.getLogger(__name__)
T = TypeVar("T")

# Seconds the providers known last outlive an empty notification.
_EMPTY_PROTECTION_GRACE = 30.0
# Seconds to finish a local write and the latest pending update on shutdown.
_FLUSH_TIMEOUT = 1.0


@asynccontextmanager
async def protected(registry: URL, source: AsyncIterator[list[T]]) -> AsyncGenerator[AsyncIterator[list[T]]]:
    """Delay an empty notification after known providers, which may be a lost session rather than their leaving.

    The registries tell neither apart, so the last provider leaving is held too.
    """
    if not registry.get_parameter(ENABLE_EMPTY_PROTECTION_KEY, boolean, False):
        yield source
        return

    latest: Latest[list[T]] = Latest()
    holding = False
    pending: anyio.CancelScope | None = None

    async def expire(scope: anyio.CancelScope) -> None:
        nonlocal holding, pending
        with scope:
            await anyio.sleep(_EMPTY_PROTECTION_GRACE)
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
    """Yield what ``subscribe`` notifies, and until its first notification what ``snapshot`` holds of an earlier run.

    While an optional center cannot be reached at the start, the providers
    of the snapshot stand in for its answer, until it answers. Each notification
    replaces the snapshot behind the reference, the latest when several
    wait; providers whose URLs carry a credential or a token are left out
    of the file.
    """
    latest: Latest[list[URL]] = Latest()
    saving: Latest[list[URL]] = Latest()
    # The directory cancels its subscription even on normal shutdown. Only shield local disk I/O.
    writer = anyio.CancelScope(shield=True)
    live = False

    async def receive(urls: list[URL]) -> None:
        nonlocal live
        live = True
        latest.publish(urls)
        saving.publish(urls)

    async def save() -> None:
        with writer:
            async for urls in saving:
                # Do not persist credentials or turn a masked token into a callable address.
                public = [
                    str(url)
                    for url in urls
                    if not url.userinfo and str(url) == url.render_as_string(hide_secrets=False)
                ]
                await snapshot.write(dump_json(public) if public else None)

    async with create_background_task_group() as tasks:
        tasks.start_soon(save)
        try:
            await tasks.start(partial(follow, retry_first=deferred), subscribe, receive, "registry snapshots")
            if not live:
                text = await snapshot.read()
                if text is not None and not live:
                    try:
                        urls = [URL.parse(item) for item in load_json(text)]
                    except (TypeError, AttributeError, ValueError):
                        _logger.warning("Ignoring invalid registry snapshot in %s", snapshot.path)
                    else:
                        latest.publish(urls)
                if not live and latest.empty:
                    latest.publish([])
            yield aiter(latest)
        finally:
            # Stop notifications and drain the last one, including a removal that raced with shutdown.
            saving.close()
            writer.deadline = anyio.current_time() + _FLUSH_TIMEOUT
            tasks.cancel_scope.cancel()
