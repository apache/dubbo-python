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

import itertools
from contextlib import asynccontextmanager

import anyio
import pytest

from dubbo.config_center import ConfigCenter, get_config_watches, watches
from dubbo.extension import ApplicationScope, ExtensionError, extensions
from dubbo.url import APPLICATION_SCOPE, URL

pytestmark = pytest.mark.anyio


async def test_the_followers_of_an_entry_share_one_watch_which_ends_with_the_last(config_store):
    create = config_store.create
    watching: list[tuple[str, str]] = []

    def counting(url: URL):
        center = create(url)

        class Counting(type(center)):
            __slots__ = ()

            @asynccontextmanager
            async def watch(self, key, *, group):
                watching.append((key, group))
                try:
                    async with super().watch(key, group=group) as texts:
                        yield texts
                finally:
                    watching.remove((key, group))

        center.__class__ = Counting
        return center

    extensions.register(ConfigCenter, "counting", counting)
    config_store.put("k", "first")

    with anyio.fail_after(5):
        async with ApplicationScope() as scope:
            shared = await get_config_watches(URL(protocol="counting", attributes={APPLICATION_SCOPE: scope}))
            async with shared.follow("k", group="dubbo") as one, shared.follow("k", group="dubbo") as other:
                assert (await anext(one), await anext(other)) == ("first", "first")
                config_store.put("k", "second")
                assert (await anext(one), await anext(other)) == ("second", "second")
                assert watching == [("k", "dubbo")]
            await anyio.wait_all_tasks_blocked()

            assert watching == []


async def test_a_center_that_cannot_be_reached_fails_later_requests_at_once_until_it_connects_in_the_background(
    config_store, monkeypatch
):
    monkeypatch.setattr(watches, "backoff", lambda: itertools.repeat(5.0))
    create = config_store.create
    attempts: list[float] = []

    def unreachable(url: URL):
        center = create(url)

        class Unreachable(type(center)):
            __slots__ = ()

            async def __aenter__(self):
                attempts.append(anyio.current_time())
                # The first attempt runs into the timeout of its client.
                if len(attempts) == 1:
                    await anyio.sleep(3)
                    raise OSError("timed out")
                return await super().__aenter__()

        center.__class__ = Unreachable
        return center

    extensions.register(ConfigCenter, "unreachable", unreachable)
    started = anyio.current_time()

    async with ApplicationScope() as scope:
        shared = await get_config_watches(URL(protocol="unreachable", attributes={APPLICATION_SCOPE: scope}))
        for _ in range(3):
            with pytest.raises(OSError, match="timed out"):
                await shared.center()
        failed = anyio.current_time() - started
        # The next attempt comes one delay after the first failed.
        await anyio.sleep(6)
        center = await shared.center()

    assert failed == 3
    assert [at - started for at in attempts] == [0, 8]
    assert center.connected


async def test_a_scheme_no_configuration_center_implements_fails_every_request_without_trying_again(
    isolated_extensions,
) -> None:
    started = anyio.current_time()

    async with ApplicationScope() as scope:
        shared = await get_config_watches(URL(protocol="nowhere", attributes={APPLICATION_SCOPE: scope}))
        with pytest.raises(ExtensionError, match="unknown extension 'nowhere'"):
            await shared.center()
        # Backoffs pass, and the answer stays the same, at once.
        await anyio.sleep(5)
        with pytest.raises(ExtensionError, match="unknown extension 'nowhere'"):
            await shared.center()

    assert anyio.current_time() - started == pytest.approx(5)


async def test_watches_of_a_stopped_application_refuse_requests(config_store) -> None:
    async with ApplicationScope() as scope:
        shared = await get_config_watches(URL(protocol="memory", attributes={APPLICATION_SCOPE: scope}))

    with pytest.raises(RuntimeError, match="the watches of the configuration center are closed"):
        await shared.center()
    with pytest.raises(RuntimeError, match="the watches of the configuration center are closed"):
        shared.follow("k", group="dubbo")


async def test_a_center_that_fails_again_is_tried_after_each_delay_and_requests_fail_with_the_last_failure(
    config_store, monkeypatch
):
    monkeypatch.setattr(watches, "backoff", lambda: itertools.repeat(2.0))
    create = config_store.create
    attempts: list[float] = []

    def unreachable(url: URL):
        center = create(url)

        class Unreachable(type(center)):
            __slots__ = ()

            async def __aenter__(self):
                attempts.append(anyio.current_time())
                if len(attempts) < 3:
                    raise OSError(f"refused {len(attempts)}")
                return await super().__aenter__()

        center.__class__ = Unreachable
        return center

    extensions.register(ConfigCenter, "unreachable", unreachable)
    started = anyio.current_time()

    async with ApplicationScope() as scope:
        shared = await get_config_watches(URL(protocol="unreachable", attributes={APPLICATION_SCOPE: scope}))
        with pytest.raises(OSError, match="refused 1"):
            await shared.center()
        await anyio.sleep(3)
        with pytest.raises(OSError, match="refused 2"):
            await shared.center()
        await anyio.sleep(2)
        center = await shared.center()

    assert [at - started for at in attempts] == [0, 2, 4]
    assert center.connected


async def test_a_failure_of_the_center_that_cannot_be_copied_reaches_each_request_as_it_is(isolated_extensions) -> None:
    class Keyword(Exception):
        def __init__(self, message: str, *, code: int) -> None:
            super().__init__(message)
            self.code = code

    class Broken:
        def __init__(self, url: URL) -> None:
            raise Keyword("refused", code=3)

    extensions.register(ConfigCenter, "broken", Broken)

    async with ApplicationScope() as scope:
        shared = await get_config_watches(URL(protocol="broken", attributes={APPLICATION_SCOPE: scope}))
        with pytest.raises(Keyword, match="refused") as first:
            await shared.center()
        with pytest.raises(Keyword, match="refused") as second:
            await shared.center()

    assert first.value is second.value
