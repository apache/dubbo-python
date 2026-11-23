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

import pytest

from dubbo.extension import ApplicationScope
from dubbo.registry import ServiceInstance
from dubbo.registry.nacos import NacosInstanceRegistry
from dubbo.transport.nacos import NacosInstance
from dubbo.url import APPLICATION_SCOPE, URL

pytestmark = pytest.mark.anyio


async def test_an_unconnected_registry_refuses_to_register_or_subscribe(memory_nacos) -> None:
    registry = NacosInstanceRegistry(URL.parse("nacos://127.0.0.1:8848?client=memory"))

    with pytest.raises(RuntimeError, match="the registry is not connected"):
        registry.register(ServiceInstance(app="demo", host="10.0.0.5", port=50051))
    with pytest.raises(RuntimeError, match="the registry is not connected"):
        async with registry.subscribe("demo"):
            pass


async def test_a_closed_registry_leaves_the_client_it_shares_to_the_application(memory_nacos) -> None:
    instance = ServiceInstance(app="demo", host="10.0.0.5", port=50051, metadata={"dubbo.metadata.revision": "r1"})

    async with ApplicationScope() as scope:
        url = URL.parse("nacos://127.0.0.1:8848?client=memory").replace(attributes={APPLICATION_SCOPE: scope})
        async with NacosInstanceRegistry(url) as registry, registry.register(instance):
            pass
        [client] = memory_nacos.clients
        closed_with_registry = client.closed
        with pytest.raises(RuntimeError, match="the registry is not connected"):
            registry.register(instance)

    assert (closed_with_registry, client.closed) == (False, True)


async def test_an_instance_is_the_nacos_instance_of_its_application_service_carrying_its_metadata(memory_nacos) -> None:
    instance = ServiceInstance(app="demo", host="10.0.0.5", port=50051, metadata={"dubbo.metadata.revision": "r1"})

    async with ApplicationScope() as scope:
        url = URL.parse("nacos://127.0.0.1:8848?client=memory").replace(attributes={APPLICATION_SCOPE: scope})
        async with NacosInstanceRegistry(url) as registry, registry.register(instance):
            kept = {key: dict(value) for key, value in memory_nacos.kept.items()}

    assert kept == {
        ("demo", "DEFAULT_GROUP"): {
            ("10.0.0.5", 50051): NacosInstance(host="10.0.0.5", port=50051, metadata={"dubbo.metadata.revision": "r1"})
        }
    }
    assert memory_nacos.kept == {}


async def test_subscribers_see_each_change_of_the_instances_of_their_application(memory_nacos) -> None:
    first = NacosInstance(host="10.0.0.5", port=50051, metadata={"dubbo.metadata.revision": "r1"})
    changed = NacosInstance(host="10.0.0.5", port=50051, metadata={"dubbo.metadata.revision": "r2"})
    other = NacosInstance(host="10.0.0.6", port=50051)

    def instance(nacos_instance: NacosInstance) -> ServiceInstance:
        return ServiceInstance(
            app="demo", host=nacos_instance.host, port=nacos_instance.port, metadata=nacos_instance.metadata
        )

    async with ApplicationScope() as scope:
        url = URL.parse("nacos://127.0.0.1:8848?client=memory").replace(attributes={APPLICATION_SCOPE: scope})
        async with NacosInstanceRegistry(url) as registry, registry.subscribe("demo") as updates:
            assert await anext(updates) == []
            seen = []
            for instances in ([first], [changed], [changed, other], []):
                memory_nacos.publish("demo", "DEFAULT_GROUP", instances)
                seen.append(await anext(updates))

    assert seen == [[instance(first)], [instance(changed)], [instance(changed), instance(other)], []]


async def test_an_instance_leaves_nacos_and_a_watch_closes_whenever_they_are_cancelled(
    memory_nacos, cancel_at_every_step
) -> None:
    instance = ServiceInstance(app="demo", host="10.0.0.5", port=50051)

    async with ApplicationScope() as scope:
        url = URL.parse("nacos://127.0.0.1:8848?client=memory").replace(attributes={APPLICATION_SCOPE: scope})
        async with NacosInstanceRegistry(url) as registry:

            async def run() -> None:
                async with registry.subscribe("demo") as updates:
                    assert await anext(updates) == []
                    async with registry.register(instance):
                        assert await anext(updates) == [instance]

            async def check(completed: bool) -> None:
                assert (memory_nacos.kept, memory_nacos.watching) == ({}, [])

            await cancel_at_every_step(run, check, sockets=False)
