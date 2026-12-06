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

import logging
from contextlib import asynccontextmanager

import anyio
import pytest

from dubbo.extension import ApplicationScope, Resource, extensions
from dubbo.registry.nacos import NacosInterfaceRegistry
from dubbo.transport.nacos import NacosError, NacosInstance, NacosNamingClient
from dubbo.url import APPLICATION_SCOPE, URL

pytestmark = pytest.mark.anyio


async def test_an_instance_that_holds_no_valid_url_is_left_out_of_the_others(isolated_extensions, caplog):
    caplog.set_level(logging.WARNING)
    bad = NacosInstance(host="10.0.0.1", port=1, metadata={"protocol": "bad protocol", "path": "test.Greeter"})
    good = NacosInstance(host="10.0.0.2", port=2, metadata={"protocol": "tri", "path": "test.Greeter"})

    class Snapshot(Resource):
        def __init__(self, url: URL) -> None:
            pass

        async def aclose(self) -> None:
            pass

        @asynccontextmanager
        async def watch(self, service: str, group: str):
            async def snapshots():
                yield [bad, good]
                await anyio.sleep_forever()

            yield snapshots()

    extensions.register(NacosNamingClient, "snapshot", Snapshot)

    async with (
        ApplicationScope() as scope,
        NacosInterfaceRegistry(
            URL.parse("nacos://127.0.0.1:8848?client=snapshot").replace(attributes={APPLICATION_SCOPE: scope})
        ) as registry,
        registry.subscribe("test.Greeter", group=None, version=None) as updates,
    ):
        with anyio.fail_after(5):
            urls = await anext(updates)

    assert [url.host for url in urls] == ["10.0.0.2"]
    assert "Ignoring the instance 10.0.0.1:1" in caplog.text


async def test_a_group_named_twice_or_with_spaces_around_it_is_watched_once(isolated_extensions):
    watched: list[str] = []

    class Empty(Resource):
        def __init__(self, url: URL) -> None:
            pass

        async def aclose(self) -> None:
            pass

        @asynccontextmanager
        async def watch(self, service: str, group: str):
            watched.append(service)

            async def snapshots():
                yield []
                await anyio.sleep_forever()

            yield snapshots()

    extensions.register(NacosNamingClient, "empty", Empty)

    async with (
        ApplicationScope() as scope,
        NacosInterfaceRegistry(
            URL.parse("nacos://127.0.0.1:8848?client=empty").replace(attributes={APPLICATION_SCOPE: scope})
        ) as registry,
        registry.subscribe("test.Greeter", group="blue, blue ,green", version=None) as updates,
    ):
        with anyio.fail_after(5):
            urls = await anext(updates)

    assert urls == []
    assert watched == ["providers:test.Greeter::blue", "providers:test.Greeter::green"]


def _provider(host: str, group: str) -> NacosInstance:
    return NacosInstance(
        host=host,
        port=50051,
        metadata={"protocol": "tri", "path": "test.Greeter", "group": group, "category": "providers"},
    )


async def test_an_unconnected_registry_refuses_to_register_or_subscribe(memory_nacos) -> None:
    registry = NacosInterfaceRegistry(URL.parse("nacos://127.0.0.1:8848?client=memory"))

    with pytest.raises(RuntimeError, match="the registry is not connected"):
        async with registry.register(URL.parse("tri://10.0.0.1:50051/test.Greeter")):
            pass
    with pytest.raises(RuntimeError, match="the registry is not connected"):
        async with registry.subscribe("test.Greeter", group=None, version=None):
            pass


async def test_a_url_without_a_host_is_refused_and_registers_nothing(memory_nacos) -> None:
    async with (
        ApplicationScope() as scope,
        NacosInterfaceRegistry(
            URL.parse("nacos://127.0.0.1:8848?client=memory").replace(attributes={APPLICATION_SCOPE: scope})
        ) as registry,
    ):
        with pytest.raises(ValueError, match="needs a host"):
            async with registry.register(URL(protocol="tri", path="test.Greeter")):
                pytest.fail("the URL was not registered")

    assert memory_nacos.kept == {}


async def test_the_first_urls_wait_for_every_group_and_follow_the_order_of_the_groups(memory_nacos) -> None:
    blue, green = _provider("10.0.0.1", "blue"), _provider("10.0.0.2", "green")
    blue_url, green_url = (
        URL(
            protocol="tri",
            host=each.host,
            port=each.port,
            path="test.Greeter",
            parameters={"group": each.metadata["group"], "category": "providers"},
        )
        for each in (blue, green)
    )
    # The group asked first is told last, and a change of it later replaces only its URLs.
    memory_nacos.delays["providers:test.Greeter::blue"] = 1
    memory_nacos.publish("providers:test.Greeter::blue", "DEFAULT_GROUP", [blue])
    memory_nacos.publish("providers:test.Greeter::green", "DEFAULT_GROUP", [green])

    async with (
        ApplicationScope() as scope,
        NacosInterfaceRegistry(
            URL.parse("nacos://127.0.0.1:8848?client=memory").replace(attributes={APPLICATION_SCOPE: scope})
        ) as registry,
        registry.subscribe("test.Greeter", group="blue,green", version=None) as updates,
    ):
        with anyio.fail_after(5):
            first = await anext(updates)
            memory_nacos.publish("providers:test.Greeter::blue", "DEFAULT_GROUP", [])
            second = await anext(updates)

    assert (first, second) == ([blue_url, green_url], [green_url])


async def test_a_group_that_cannot_be_watched_fails_the_subscription_as_it_is_and_closes_the_others(
    memory_nacos,
) -> None:
    memory_nacos.failures["providers:test.Greeter::green"] = NacosError("the server is away")

    async with (
        ApplicationScope() as scope,
        NacosInterfaceRegistry(
            URL.parse("nacos://127.0.0.1:8848?client=memory").replace(attributes={APPLICATION_SCOPE: scope})
        ) as registry,
    ):
        with pytest.raises(NacosError, match="the server is away"):
            async with registry.subscribe("test.Greeter", group="blue,green", version=None):
                pytest.fail("the subscription was not refused")

    assert memory_nacos.watching == []


async def test_providers_registered_and_watched_leave_nacos_whenever_they_are_cancelled(
    memory_nacos, cancel_at_every_step
) -> None:
    provider = URL.parse("tri://10.0.0.1:50051/test.Greeter?interface=test.Greeter&group=blue&version=1.0.0")

    async with ApplicationScope() as scope:
        url = URL.parse("nacos://127.0.0.1:8848?client=memory").replace(attributes={APPLICATION_SCOPE: scope})
        async with NacosInterfaceRegistry(url) as registry:

            async def run() -> None:
                async with registry.subscribe("test.Greeter", group="blue,green", version="1.0.0") as updates:
                    assert await anext(updates) == []
                    async with registry.register(provider):
                        assert [url.host for url in await anext(updates)] == ["10.0.0.1"]

            async def check(completed: bool) -> None:
                assert (memory_nacos.kept, memory_nacos.watching) == ({}, [])

            await cancel_at_every_step(run, check, sockets=False)
