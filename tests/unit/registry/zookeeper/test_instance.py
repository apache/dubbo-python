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
import logging
import typing
from contextlib import AsyncExitStack

import anyio
import pytest

from dubbo.extension import ApplicationScope, extensions
from dubbo.registry import ServiceInstance
from dubbo.registry.zookeeper import ZookeeperInstanceRegistry
from dubbo.transport.zookeeper import ZookeeperClient, ZookeeperError
from dubbo.url import APPLICATION_SCOPE, URL

pytestmark = pytest.mark.anyio


async def test_an_instance_watch_that_fails_after_the_first_instances_is_watched_again(memory_zookeeper, monkeypatch):
    client = extensions.get(ZookeeperClient, "memory")
    failures = 1

    class Flaky(client):
        def watch(self, path: str) -> typing.Any:
            nonlocal failures
            if path.endswith("10.0.0.6:50051") and failures:
                failures -= 1
                raise ZookeeperError("unreachable")
            return super().watch(path)

    monkeypatch.setattr("dubbo.utils.async_.backoff", lambda: itertools.repeat(0))
    extensions.register(ZookeeperClient, "flaky", Flaky)
    first = ServiceInstance(app="demo", host="10.0.0.5", port=50051)
    second = ServiceInstance(app="demo", host="10.0.0.6", port=50051)

    async with (
        ApplicationScope() as scope,
        AsyncExitStack() as stack,
        ZookeeperInstanceRegistry(
            URL.parse("zookeeper://127.0.0.1?client=flaky").replace(attributes={APPLICATION_SCOPE: scope})
        ) as discovery,
    ):
        await stack.enter_async_context(discovery.register(first))
        async with discovery.subscribe("demo") as updates:
            with anyio.fail_after(5):
                assert await anext(updates) == [first]

            await stack.enter_async_context(discovery.register(second))
            with anyio.fail_after(5):
                async for instances in updates:
                    if len(instances) == 2:
                        break

    assert sorted(instances, key=lambda instance: instance.id) == [first, second]

    assert failures == 0


@pytest.mark.parametrize(
    ("query", "root"),
    [
        ("", "/services"),
        ("&group=/dubbo-apps", "/dubbo-apps"),
        ("&rootPath=/custom/services", "/custom/services"),
        # The default root is named in any case, and then the group chooses.
        ("&rootPath=/SERVICES&group=g", "/g"),
        ("&rootPath=/custom&group=g", "/custom"),
    ],
    ids=["default", "group", "root-path", "default-root-and-group", "root-path-over-group"],
)
async def test_an_instance_is_registered_under_the_root_its_url_names(memory_zookeeper, query, root) -> None:
    instance = ServiceInstance(app="demo", host="10.0.0.5", port=50051)

    async with ApplicationScope() as scope:
        url = URL.parse(f"zookeeper://127.0.0.1?client=memory{query}").replace(attributes={APPLICATION_SCOPE: scope})
        async with ZookeeperInstanceRegistry(url) as registry, registry.register(instance):
            paths = list(memory_zookeeper.owners)

    assert paths == [f"{root}/demo/10.0.0.5:50051"]


async def test_an_unconnected_registry_refuses_to_register_or_subscribe(memory_zookeeper) -> None:
    registry = ZookeeperInstanceRegistry(URL.parse("zookeeper://127.0.0.1?client=memory"))

    with pytest.raises(RuntimeError, match="the registry is not connected"):
        registry.register(ServiceInstance(app="demo", host="10.0.0.5", port=50051))
    with pytest.raises(RuntimeError, match="the registry is not connected"):
        async with registry.subscribe("demo"):
            pass


@pytest.mark.parametrize(
    "junk",
    [
        b"not json",
        b"[]",
        b'{"name": "demo", "address": "10.0.0.7"}',
        b'{"name": "demo", "address": "10.0.0.7", "port": "x"}',
    ],
    ids=["not-json", "not-an-object", "no-port", "port-not-a-number"],
)
async def test_a_node_that_holds_no_service_instance_is_ignored_with_a_warning(memory_zookeeper, caplog, junk) -> None:
    instance = ServiceInstance(app="demo", host="10.0.0.5", port=50051)
    memory_zookeeper.put("/services/demo/10.0.0.7:50051", junk)

    async with ApplicationScope() as scope:
        url = URL.parse("zookeeper://127.0.0.1?client=memory").replace(attributes={APPLICATION_SCOPE: scope})
        async with (
            ZookeeperInstanceRegistry(url) as registry,
            registry.register(instance),
            registry.subscribe("demo") as updates,
        ):
            with anyio.fail_after(5):
                instances = await anext(updates)

    assert instances == [instance]
    assert [(record.name, record.levelno) for record in caplog.records] == [
        ("dubbo.registry.zookeeper.instance", logging.WARNING)
    ]
