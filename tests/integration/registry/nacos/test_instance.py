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

import uuid
from contextlib import AsyncExitStack

import anyio
import pytest

from dubbo.registry import ServiceInstance
from dubbo.registry.nacos import NacosInstanceRegistry
from dubbo.transport.nacos import DEFAULT_GROUP, NacosInstance, get_nacos_naming_client

pytestmark = [pytest.mark.anyio, pytest.mark.nacos]


@pytest.mark.parametrize(
    "query", ["", "group", "nacos-group"], ids=["default-group", "registry-group", "nacos-group-overrides"]
)
async def test_application_instances_use_the_application_service_and_selected_nacos_group(
    opened, register, group, query
):
    parameters, expected_group = {
        "": ("", DEFAULT_GROUP),
        "group": (f"group={group}", group),
        "nacos-group": (f"group=other&nacos.group={group}", group),
    }[query]
    registry = await opened(NacosInstanceRegistry, parameters)
    instance = ServiceInstance(
        app=f"orders-{uuid.uuid4().hex}", host="10.0.0.2", port=50051, metadata={"dubbo.metadata.revision": "a1"}
    )
    client = await get_nacos_naming_client(registry.url)
    raw = NacosInstance(host=instance.host, port=instance.port, metadata=instance.metadata)

    with anyio.fail_after(10):
        async with (
            registry.subscribe(instance.app) as snapshots,
            client.watch(instance.app, expected_group) as raw_snapshots,
        ):
            assert await anext(snapshots) == []
            release = await register(registry, instance)
            async for instances in snapshots:
                if instances:
                    break
            assert instances == [instance]
            async for instances in raw_snapshots:
                if instances:
                    break
            assert instances == [raw]

            await release()
            async for instances in snapshots:
                if not instances:
                    break
            assert instances == []


async def test_an_instance_registered_again_replaces_the_metadata_of_the_earlier_one(opened, group):
    app = f"orders-{uuid.uuid4().hex}"
    registry = await opened(NacosInstanceRegistry, f"group={group}")
    old = ServiceInstance(app=app, host="10.0.0.2", port=50051, metadata={"dubbo.metadata.revision": "r1"})
    new = ServiceInstance(app=app, host="10.0.0.2", port=50051, metadata={"dubbo.metadata.revision": "r2"})

    with anyio.fail_after(10):
        async with registry.subscribe(app) as snapshots:
            assert await anext(snapshots) == []
            async with AsyncExitStack() as stack:
                earlier = AsyncExitStack()
                await earlier.enter_async_context(registry.register(old))
                async for instances in snapshots:
                    if instances == [old]:
                        break

                # The change of the metadata of an instance is a change of the instances.
                await stack.enter_async_context(registry.register(new))
                async for instances in snapshots:
                    if instances == [new]:
                        break

                # The keeper that was replaced leaves the instance to the one that replaced it, which the instance
                # registered next shows, as it registers the instances of the service together.
                await earlier.aclose()
                sentinel = ServiceInstance(app=app, host="10.0.0.2", port=50052)
                await stack.enter_async_context(registry.register(sentinel))
                async for instances in snapshots:
                    if len(instances) == 2:
                        break
                assert sorted(instances, key=lambda instance: instance.port) == [new, sentinel]
            async for instances in snapshots:
                if not instances:
                    break


async def test_the_instances_of_an_application_at_several_ports_leave_one_by_one(opened, register, group):
    app = f"orders-{uuid.uuid4().hex}"
    registry = await opened(NacosInstanceRegistry, f"group={group}")
    first, second = (ServiceInstance(app=app, host="10.0.0.2", port=port) for port in (50051, 50052))

    with anyio.fail_after(10):
        async with registry.subscribe(app) as snapshots:
            assert await anext(snapshots) == []
            release_first = await register(registry, first)
            await register(registry, second)
            async for instances in snapshots:
                if len(instances) == 2:
                    break
            assert sorted(instances, key=lambda instance: instance.port) == [first, second]

            await release_first()
            async for instances in snapshots:
                if len(instances) == 1:
                    break
            assert instances == [second]
