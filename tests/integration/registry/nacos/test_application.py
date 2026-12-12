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

import typing
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
import pytest
from google.protobuf.wrappers_pb2 import StringValue
from v2.nacos import ConfigParam

import dubbo
from dubbo import Dubbo
from dubbo.config import (
    ApplicationConfig,
    ConfigCenterConfig,
    MetadataType,
    ProtocolConfig,
    ReferenceConfig,
    RegistryConfig,
    RegistryMode,
    ServiceConfig,
    ShutdownConfig,
)
from dubbo.extension import ApplicationScope
from dubbo.metadata import MetadataInfo
from dubbo.transport.nacos import NacosInstance, get_nacos_config_client, get_nacos_naming_client
from dubbo.url import APPLICATION_SCOPE, URL

pytestmark = [pytest.mark.anyio, pytest.mark.nacos]


@dubbo.service("test.nacos.Greeter")
class Greeter(typing.Protocol):
    @dubbo.method("Greet")
    async def greet(self, request: StringValue) -> StringValue: ...


class GreeterImpl(Greeter):
    async def greet(self, request: StringValue) -> StringValue:
        return StringValue(value=f"hello {request.value}")


@pytest.mark.parametrize("mode", [RegistryMode.INTERFACE, RegistryMode.INSTANCE])
async def test_a_consumer_calls_a_provider_found_in_nacos(mode, nacos):
    group = f"test-{uuid.uuid4().hex}"
    registry = RegistryConfig(address=f"nacos://{nacos}", group=group, mode=mode)
    app = Dubbo(
        application=ApplicationConfig(name=f"greeter-{group}"),
        registries={"nacos": registry},
        protocols={"tri": ProtocolConfig(name="tri", host="127.0.0.1", port=0)},
        shutdown=ShutdownConfig(unregister_wait=0),
        env_prefix=None,
    )
    app.export(GreeterImpl())
    caller = Dubbo(
        application=ApplicationConfig(name=f"caller-{group}"), registries={"nacos": registry}, env_prefix=None
    )
    greeter = caller.refer(Greeter)

    async with app, caller:
        assert await greeter.greet(StringValue(value="nacos")) == StringValue(value="hello nacos")


_REMOTE_INTERFACE = f"test.nacos.Remote{uuid.uuid4().hex}"


@dubbo.service(_REMOTE_INTERFACE)
class RemoteGreeter(typing.Protocol):
    @dubbo.method("Greet")
    async def greet(self, request: StringValue) -> StringValue: ...


class RemoteGreeterImpl(RemoteGreeter):
    async def greet(self, request: StringValue) -> StringValue:
        return StringValue(value=f"hello {request.value}")


async def test_a_consumer_calls_a_provider_whose_metadata_and_mapping_are_in_nacos(nacos):
    group = f"test-{uuid.uuid4().hex}"
    namespace = f"test-{uuid.uuid4().hex}"
    app_name = f"greeter-{group}"
    registry = RegistryConfig(address=f"nacos://{nacos}", group=group, namespace=namespace, mode=RegistryMode.INSTANCE)
    app = Dubbo(
        application=ApplicationConfig(name=app_name, metadata_type=MetadataType.REMOTE),
        registries={"nacos": registry},
        protocols={"tri": ProtocolConfig(name="tri", host="127.0.0.1", port=0)},
        shutdown=ShutdownConfig(unregister_wait=0),
        env_prefix=None,
    )
    app.export(RemoteGreeterImpl())
    caller = Dubbo(
        application=ApplicationConfig(name=f"caller-{group}"), registries={"nacos": registry}, env_prefix=None
    )
    greeter = caller.refer(RemoteGreeter)

    async with ApplicationScope() as scope:
        url = URL.parse(f"nacos://{nacos}?namespace={namespace}&group={group}").replace(
            attributes={APPLICATION_SCOPE: scope}
        )
        config = await get_nacos_config_client(url)
        naming = await get_nacos_naming_client(url)
        async with app, caller:
            # A provider of remote metadata serves none itself, so the call shows that the consumer found the
            # application by the mapping, and its metadata, in Nacos.
            with anyio.fail_after(30):
                assert await greeter.greet(StringValue(value="nacos")) == StringValue(value="hello nacos")

            async with naming.watch(app_name, group) as snapshots:
                with anyio.fail_after(10):
                    [instance] = await anext(snapshots)
            revision = instance.metadata["dubbo.metadata.revision"]
            with anyio.fail_after(10):
                while (mapping := await config.get(_REMOTE_INTERFACE, "mapping")) is None:
                    await anyio.sleep(0.05)
                while (stored := await config.get(app_name, revision)) is None:
                    await anyio.sleep(0.05)

        info = MetadataInfo.from_json(stored)
        assert (mapping, info.app, [service.name for service in info.services.values()]) == (
            app_name,
            app_name,
            [_REMOTE_INTERFACE],
        )
        assert info.revision == revision
        for data_id, config_group in ((_REMOTE_INTERFACE, "mapping"), (app_name, revision)):
            await config._connected().remove_config(ConfigParam(data_id=data_id, group=config_group))


_RULE_KEY = "greeter-app.configurators"


def _rule(weight: int) -> str:
    return f"scope: application\nkey: greeter-app\nconfigs:\n  - {{side: provider, parameters: {{weight: {weight}}}}}\n"


@pytest.fixture
async def rules(nacos):
    """The group and Nacos namespace of a provider, whose override rules are the configurations of the namespace.

    Yields the name of both, a function that watches the weights that the instances of the provider register, and a
    function that writes the rule of a weight as an operator's tool does, without comparing, or removes it.
    """
    name = f"test-{uuid.uuid4().hex}"
    async with ApplicationScope() as scope:
        url = URL.parse(f"nacos://{nacos}?namespace={name}&group={name}").replace(attributes={APPLICATION_SCOPE: scope})
        config = await get_nacos_config_client(url)
        naming = await get_nacos_naming_client(url)
        service = config._connected()

        async def weight(mode: RegistryMode, instance: NacosInstance) -> str | None:
            # An instance of an application has the weight in the remote metadata of its revision.
            if mode is RegistryMode.INTERFACE:
                return instance.metadata.get("weight")
            revision = instance.metadata["dubbo.metadata.revision"]
            # The server may take a moment to serve what was just written.
            while (stored := await config.get("greeter-app", revision)) is None:
                await anyio.sleep(0.05)
            [info] = MetadataInfo.from_json(stored).services.values()
            return info.params.get("weight")

        @asynccontextmanager
        async def watch(mode: RegistryMode) -> AsyncIterator[AsyncIterator[str | None]]:
            """Watch the weight of the provider, once it has registered one instance only."""
            service_name = "providers:test.nacos.Greeter::" if mode is RegistryMode.INTERFACE else "greeter-app"
            async with naming.watch(service_name, name) as snapshots:

                async def weights() -> AsyncIterator[str | None]:
                    async for instances in snapshots:
                        if len(instances) == 1:
                            yield await weight(mode, instances[0])

                yield weights()

        async def publish(weight: int | None) -> None:
            if weight is None:
                await service.remove_config(ConfigParam(data_id=_RULE_KEY, group="dubbo"))
            else:
                await service.publish_config(ConfigParam(data_id=_RULE_KEY, group="dubbo", content=_rule(weight)))

        yield name, watch, publish

        await publish(None)


def _provider(nacos: str, mode: RegistryMode, name: str) -> Dubbo:
    app = Dubbo(
        application=ApplicationConfig(name="greeter-app", metadata_type=MetadataType.REMOTE),
        registries={"nacos": RegistryConfig(address=f"nacos://{nacos}", group=name, namespace=name, mode=mode)},
        protocols={"tri": ProtocolConfig(name="tri", host="127.0.0.1", port=0)},
        config_center=ConfigCenterConfig(address=f"nacos://{nacos}", namespace=name, check=False),
        shutdown=ShutdownConfig(unregister_wait=0),
        env_prefix=None,
    )
    app.export(GreeterImpl())
    return app


async def _until(weights, expected: str | None) -> None:
    async for weight in weights:
        if weight == expected:
            return
    pytest.fail("the watch ended before the expected change")


@pytest.mark.parametrize("mode", [RegistryMode.INTERFACE, RegistryMode.INSTANCE], ids=["interface", "instance"])
async def test_an_override_rule_in_nacos_changes_what_a_provider_registers_until_it_is_removed(nacos, rules, mode):
    name, watch, publish = rules

    async with _provider(nacos, mode, name), watch(mode) as weights:
        with anyio.fail_after(60):
            await _until(weights, None)

            await publish(50)
            await _until(weights, "50")

            await publish(None)
            await _until(weights, None)


@pytest.mark.parametrize("mode", [RegistryMode.INTERFACE, RegistryMode.INSTANCE], ids=["interface", "instance"])
async def test_override_rules_in_nacos_that_change_in_quick_succession_leave_one_registration_of_the_last(
    nacos, rules, mode
):
    name, watch, publish = rules

    async with _provider(nacos, mode, name), watch(mode) as weights:
        with anyio.fail_after(60):
            await _until(weights, None)
            for weight in range(1, 31):
                await publish(weight)
            await _until(weights, "30")

            # Whatever a registration under way has left behind is told by now, and a watch begun now finds one.
            await anyio.sleep(1)
            async with watch(mode) as settled:
                assert await anext(settled) == "30"


async def test_nacos_instance_metadata_preserves_http1_capabilities(nacos):
    group = f"test-{uuid.uuid4().hex}"
    # The service-to-application mapping is shared across naming groups within a namespace.
    registry = RegistryConfig(address=f"nacos://{nacos}", group=group, namespace=group, mode=RegistryMode.INSTANCE)
    app = Dubbo(
        application=ApplicationConfig(name=f"greeter-{group}"),
        registries={"nacos": registry},
        protocols={"tri": ProtocolConfig(host="127.0.0.1", port=0)},
        shutdown=ShutdownConfig(unregister_wait=0),
        env_prefix=None,
    )
    app.export(GreeterImpl(), config=ServiceConfig(content_types=("application/proto",)))
    caller = Dubbo(
        application=ApplicationConfig(name=f"caller-{group}"), registries={"nacos": registry}, env_prefix=None
    )
    greeter = caller.refer(Greeter, config=ReferenceConfig(http_version="1.1", content_type="application/proto"))
    async with app, caller:
        assert await greeter.greet(StringValue(value="nacos")) == StringValue(value="hello nacos")
        with dubbo.outgoing(content_type="application/json"), pytest.raises(dubbo.RpcError, match="no compatible"):
            await greeter.greet(StringValue(value="nacos"))
