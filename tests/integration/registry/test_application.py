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
import json
import logging
import socket
import typing
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qsl, unquote_plus, urlencode

import anyio
import pytest
from google.protobuf.wrappers_pb2 import StringValue

import dubbo
from dubbo import Dubbo, RpcError, Status
from dubbo.config import (
    ApplicationConfig,
    ConfigError,
    ConsumerConfig,
    MetadataReportConfig,
    MetadataType,
    MethodConfig,
    ProtocolConfig,
    ProviderConfig,
    ReferenceConfig,
    RegistryMode,
    ServiceConfig,
    ShutdownConfig,
    TLSConfig,
    TripleConfig,
)
from dubbo.constants import DEFAULT_ROUTERS
from dubbo.extension import ApplicationScope, ExtensionError, extensions
from dubbo.metadata.report.zookeeper import ZookeeperMetadataReport
from dubbo.metadata.service.server import MetadataStore
from dubbo.protocol.dubbo.client import DubboClient
from dubbo.protocol.served import ServedExporter
from dubbo.protocol.triple import TripleProtocol
from dubbo.protocol.triple.invoker import TripleInvoker
from dubbo.registry.zookeeper import ZookeeperInstanceRegistry
from dubbo.registry.zookeeper.interface import ZookeeperInterfaceRegistry, _parse_full_string
from dubbo.transport.http.h2.aio import AioH2Client
from dubbo.transport.tls import CertificateProvider
from dubbo.url import APPLICATION_SCOPE, URL

pytestmark = pytest.mark.anyio
# The routers of references that consumer_updates follows.
_UPDATES = (*DEFAULT_ROUTERS, "updates")


@pytest.mark.parametrize("mode", [RegistryMode.INTERFACE, RegistryMode.INSTANCE, RegistryMode.ALL])
async def test_delayed_export_joins_an_existing_instance_and_leaves_with_it(
    registry_address, greeter_contract, greeter_impl_type, echo_impl_type, echo_contract, provider, consumer, mode
):
    settings = ProviderConfig(delay=0.3, services={"test.registry.Echo": ServiceConfig(delay=0)})
    app = provider(registry_address, mode, settings=settings)
    app.export(greeter_impl_type())
    app.export(echo_impl_type())
    caller = consumer(registry_address, mode)
    greeter = caller.refer(greeter_contract)
    echo = caller.refer(echo_contract)
    message = StringValue(value="one")
    async with app:
        assert "test.registry.Greeter" not in {url.path for url in app.exported_urls}
        assert "test.registry.Echo" in {url.path for url in app.exported_urls}
        async with caller:
            assert await greeter.greet(message) == StringValue(value="a: hello one")
            assert await echo.echo(message) == message
            # A call may arrive via the first registration while the second is still publishing.
            # The exported URL snapshot follows the last registration.
            with anyio.fail_after(5):
                while "test.registry.Greeter" not in {url.path for url in app.exported_urls}:
                    await anyio.sleep(0.01)
            assert len({url.port for url in app.exported_urls}) == 1


async def test_stopping_before_a_delayed_export_does_not_open_a_listener(greeter_impl_type):
    [port] = _free_ports(1)
    protocols = {"tri": ProtocolConfig(host="127.0.0.1", port=port)}
    app = Dubbo(protocols=protocols, provider=ProviderConfig(delay=60), env_prefix=None)
    app.export(greeter_impl_type())
    async with app:
        assert not app.exported_urls
        with pytest.raises(OSError, match="connect"):
            await anyio.connect_tcp("127.0.0.1", port)
    again = Dubbo(protocols=protocols, env_prefix=None)
    again.export(greeter_impl_type())
    async with again:
        assert again.exported_urls[0].port == port


@pytest.mark.parametrize("init", [True, False])
async def test_deferred_subscription_is_distinct_from_lazy_connection(
    registry_address, greeter_contract, greeter_impl_type, consumer, provider, zk, monkeypatch, init
):
    app = provider(registry_address, RegistryMode.INTERFACE)
    app.export(greeter_impl_type())
    caller = consumer(registry_address, RegistryMode.INTERFACE, init=init, lazy=True)
    greeter = caller.refer(greeter_contract)
    attempts = []
    connect = AioH2Client._open_connection

    async def record(self):
        attempts.append(self)
        return await connect(self)

    async def call():
        assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")

    monkeypatch.setattr(AioH2Client, "_open_connection", record)
    root = "/" + URL.parse(registry_address).parameters["group"] + "/test.registry.Greeter/consumers"
    async with app, zk(registry_address) as client:
        async with caller:
            assert len(await client.children(root)) == int(init)
            assert not attempts
            async with anyio.create_task_group() as group:
                for _ in range(3):
                    group.start_soon(call)
            assert len(await client.children(root)) == len(attempts) == 1
        assert not await client.children(root)


async def test_a_consumer_calls_a_provider_found_by_interface(
    registry_address, greeter_contract, greeter_impl_type, consumer, provider, zk
):
    app = provider(registry_address, RegistryMode.INTERFACE, version="2026.1")
    app.export(greeter_impl_type())
    caller = consumer(registry_address, RegistryMode.INTERFACE)
    greeter = caller.refer(greeter_contract)

    async with app, caller:
        assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")

        async with zk(registry_address) as client:
            root = "/" + URL.parse(registry_address).parameters["group"]
            providers = await client.children(f"{root}/test.registry.Greeter/providers")
            consumers = await client.children(f"{root}/test.registry.Greeter/consumers")
            assert await client.children(f"{root}/test.registry.Greeter") == ["consumers", "providers"]

    [node] = providers
    url = _parse_full_string(unquote_plus(node))
    assert url.parameters["application.version"] == "2026.1"
    assert "version" not in url.parameters
    assert (url.protocol, url.host, url.path) == ("tri", "127.0.0.1", "test.registry.Greeter")
    assert {key: url.parameters[key] for key in ("application", "interface", "methods", "side", "dubbo")} == {
        "application": "greeter-app",
        "interface": "test.registry.Greeter",
        "methods": "Greet",
        "side": "provider",
        "dubbo": "2.0.2",
    }
    [node] = consumers
    url = _parse_full_string(unquote_plus(node))
    assert (url.protocol, url.host, url.parameters["category"], url.parameters["side"]) == (
        "consumer",
        "127.0.0.1",
        "consumers",
        "consumer",
    )


@pytest.mark.zookeeper
@pytest.mark.parametrize(
    ("provider_default", "service_setting", "dynamic"), [(None, None, False), (True, None, True), (True, False, False)]
)
async def test_session_ownership_of_interface_registrations(
    real_registry_address, registry_config, greeter_impl_type, zk, provider_default, service_setting, dynamic
):
    registry = registry_config(real_registry_address, mode=RegistryMode.INTERFACE, dynamic=False, simplified=True)
    app = Dubbo(
        application=ApplicationConfig(name="greeter-app"),
        registries={"zk": registry},
        protocols={"tri": ProtocolConfig(host="127.0.0.1", port=0)},
        provider=ProviderConfig(dynamic=provider_default),
        shutdown=ShutdownConfig(unregister_wait=0),
        env_prefix=None,
    )
    app.export(greeter_impl_type(), config=ServiceConfig(dynamic=service_setting))
    root = f"/{registry.group}/test.registry.Greeter/providers"
    async with zk(real_registry_address) as client:
        async with app:
            [node] = await client.children(root)
            stat = await anyio.to_thread.run_sync(client._kazoo.exists, f"{root}/{node}")
            assert bool(stat.ephemeralOwner) == dynamic
        assert await client.children(root) == []


@pytest.mark.parametrize(
    ("enabled", "mode", "expected"),
    [
        (False, RegistryMode.INSTANCE, False),
        (True, RegistryMode.INSTANCE, True),
        (True, RegistryMode.INTERFACE, False),
        (True, RegistryMode.ALL, True),
    ],
)
async def test_a_consumer_only_instance_has_a_real_address_and_no_provider_mappings(
    registry_address, registry_config, greeter_contract, zk, enabled, mode, expected
):
    registry = registry_config(registry_address, mode=mode)
    caller = Dubbo(
        application=ApplicationConfig(name="pure-consumer", register_consumer=enabled),
        protocols={"tri": ProtocolConfig(host="127.0.0.1")},
        registries={"zk": registry},
        env_prefix=None,
    )
    caller.refer(greeter_contract, config=ReferenceConfig(check=False))
    root = f"/{registry.group}"
    async with zk(registry_address) as client:
        async with caller:
            nodes = await client.children(root + "/pure-consumer")
            assert bool(nodes) == expected
            assert await client.get(root + "/mapping/test.registry.Greeter") is None
            if expected:
                assert nodes == [f"127.0.0.1:{caller.exported_urls[0].port}"]
                instance = json.loads(await client.get(root + "/pure-consumer/" + nodes[0]))
                metadata = instance["payload"]["metadata"]
                assert json.loads(metadata["dubbo.endpoints"]) == []
                assert metadata["dubbo.metadata.revision"] == "0"
            else:
                assert caller.exported_urls == ()
        assert not await client.children(root + "/pure-consumer")


async def test_an_optional_registry_recovers_publication_subscription_and_consumer_registration(
    registry_address, monkeypatch, greeter_contract, greeter_impl_type, consumer, provider, consumer_updates, zk
):
    available = anyio.Event()
    connect = ZookeeperInterfaceRegistry.__aenter__

    async def offline(registry):
        if not available.is_set():
            raise ConnectionError("registry offline")
        return await connect(registry)

    monkeypatch.setattr(ZookeeperInterfaceRegistry, "__aenter__", offline)
    monkeypatch.setattr("dubbo.application._CHECK_GRACE", 0.05)
    required = provider(registry_address, RegistryMode.INTERFACE)
    required.export(greeter_impl_type())
    with pytest.raises(ConnectionError, match="registry offline"):
        async with required:
            pytest.fail("a required registry must fail startup")

    address = registry_address + "&check=false"
    checked = consumer(address, RegistryMode.INTERFACE)
    checked.refer(greeter_contract)
    with pytest.raises(RpcError, match="UNAVAILABLE"):
        async with checked:
            pytest.fail("the reference still requires a provider")

    app = provider(address, RegistryMode.INTERFACE)
    app.export(greeter_impl_type())
    caller = consumer(address, RegistryMode.INTERFACE, check=False, routers=_UPDATES)
    greeter = caller.refer(greeter_contract)
    root = "/" + URL.parse(registry_address).parameters["group"] + "/test.registry.Greeter"
    async with zk(registry_address) as registry:
        async with app, caller:
            with pytest.raises(RpcError, match="UNAVAILABLE"):
                await greeter.greet(StringValue(value="b"))
            available.set()
            await consumer_updates.wait_for(bool)
            assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")
            with anyio.fail_after(5):
                while not await registry.children(root + "/consumers"):
                    await anyio.sleep(0.01)
            assert len(await registry.children(root + "/providers")) == 1
            assert len(await registry.children(root + "/consumers")) == 1
        assert await registry.children(root + "/consumers") == []
        assert await registry.children(root + "/providers") == []


@pytest.mark.real_clock
async def test_a_reference_uses_cached_urls_only_until_the_optional_registry_answers(
    registry_address,
    registry_config,
    monkeypatch,
    tmp_path,
    provider,
    greeter_impl_type,
    greeter_contract,
    consumer_updates,
    zk,
):
    path = tmp_path / "registry.db"
    registry = registry_config(registry_address, mode=RegistryMode.INTERFACE, file=str(path), check=False)

    def create():
        caller = Dubbo(
            application=ApplicationConfig(name="caller-app"),
            registries={"zk": registry},
            env_prefix=None,
        )
        return caller, caller.refer(greeter_contract, config=ReferenceConfig(routers=_UPDATES))

    app = provider(registry_address, RegistryMode.INTERFACE)
    app.export(greeter_impl_type())
    first, _ = create()
    async with app:
        async with first:
            assert path.exists()
        offline = True
        connect = ZookeeperInterfaceRegistry.__aenter__

        async def failing(client):
            if offline:
                raise ConnectionError("registry offline")
            return await connect(client)

        monkeypatch.setattr(ZookeeperInterfaceRegistry, "__aenter__", failing)
        cached, greeter = create()
        async with cached:
            assert await greeter.greet(StringValue(value="cache")) == StringValue(value="a: hello cache")
            since = len(consumer_updates.snapshots)
            root = f"/{registry.group}/test.registry.Greeter/providers"
            async with zk(registry_address) as client:
                [node] = await client.children(root)
                await client.delete(f"{root}/{node}")
            offline = False
            await consumer_updates.wait_for(lambda urls: not urls, since=since)
            with pytest.raises(RpcError, match="UNAVAILABLE"):
                await greeter.greet(StringValue(value="deleted"))


async def test_the_metadata_center_has_its_own_startup_check_and_retries_before_publishing(
    registry_address, monkeypatch, greeter_impl_type, provider, zk
):
    original = ZookeeperMetadataReport.register_service_app_mapping
    attempts = []
    times = []

    async def fail_first(report, interface, app):
        attempts.append((interface, app))
        times.append(anyio.current_time())
        if len(attempts) < 3:
            raise ConnectionError("metadata center offline")
        await original(report, interface, app)

    monkeypatch.setattr(ZookeeperMetadataReport, "register_service_app_mapping", fail_first)
    report = MetadataReportConfig(address=registry_address, check=True, retry_times=1, retry_period=0.01)
    app = provider(registry_address + "&check=false", RegistryMode.INSTANCE, metadata_report=report)
    app.export(greeter_impl_type())
    with pytest.raises(ConnectionError, match="metadata center offline"):
        async with app:
            pytest.fail("the explicit metadata center is required")
    assert len(attempts) == 2
    attempts.clear()
    report = MetadataReportConfig(address=registry_address, check=False, retry_times=1, retry_period=0.01)
    app = provider(registry_address, RegistryMode.INSTANCE, metadata_report=report, mapping_retry_interval=0.1)
    app.export(greeter_impl_type())
    root = "/" + URL.parse(registry_address).parameters["group"]
    async with zk(registry_address) as registry:
        assert not await registry.children(root + "/greeter-app")
        async with app:
            with anyio.fail_after(5):
                while not await registry.children(root + "/greeter-app"):
                    await anyio.sleep(0.01)
            assert times[-1] - times[-2] >= 0.1
            assert attempts == [("test.registry.Greeter", "greeter-app")] * 3
            assert await registry.get(root + "/mapping/test.registry.Greeter") == b"greeter-app"
        assert not await registry.children(root + "/greeter-app")


async def test_a_provider_whose_filters_cannot_load_is_left_out_and_its_invoker_closed(
    registry_address, monkeypatch, greeter_contract, greeter_impl_type, consumer, provider
):
    closed = anyio.Event()
    aclose = TripleInvoker.aclose

    async def recording(invoker):
        await aclose(invoker)
        closed.set()

    monkeypatch.setattr(TripleInvoker, "aclose", recording)
    app = provider(registry_address, RegistryMode.INTERFACE)
    app.export(greeter_impl_type())
    caller = consumer(registry_address, RegistryMode.INTERFACE, check=False, attempt_filters=("missing",))
    greeter = caller.refer(greeter_contract)

    with anyio.fail_after(5):
        async with app, caller:
            await closed.wait()
            with pytest.raises(RpcError, match="UNAVAILABLE"):
                await greeter.greet(StringValue(value="b"))


async def test_a_simplified_registry_gets_only_what_consumers_need(
    registry_address, greeter_contract, greeter_impl_type, consumer, provider, zk
):
    address = f"{registry_address}&simplified=true&extra-keys=timestamp"
    app = provider(address, RegistryMode.INTERFACE)
    app.export(greeter_impl_type())
    caller = consumer(address, RegistryMode.INTERFACE)
    greeter = caller.refer(greeter_contract)

    async with app, caller:
        assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")

        async with zk(registry_address) as client:
            root = "/" + URL.parse(registry_address).parameters["group"]
            [provider_node] = await client.children(f"{root}/test.registry.Greeter/providers")
            [consumer_node] = await client.children(f"{root}/test.registry.Greeter/consumers")

    url = _parse_full_string(unquote_plus(provider_node))
    assert set(url.parameters) == {"application", "dubbo", "release", "side", "timestamp"}
    url = _parse_full_string(unquote_plus(consumer_node))
    assert set(url.parameters) == {"application", "dubbo", "release", "category", "check"}


async def test_the_tags_of_services_and_references_are_registered(
    registry_address, greeter_contract, greeter_impl_type, consumer, provider, zk
):
    app = provider(registry_address, RegistryMode.INTERFACE, settings=ProviderConfig(tag="gray"))
    app.export(greeter_impl_type())
    caller = consumer(registry_address, RegistryMode.INTERFACE, tag="blue")
    caller.refer(greeter_contract)

    async with app, caller, zk(registry_address) as client:
        root = "/" + URL.parse(registry_address).parameters["group"]
        [provider_node] = await client.children(f"{root}/test.registry.Greeter/providers")
        [consumer_node] = await client.children(f"{root}/test.registry.Greeter/consumers")

    assert _parse_full_string(unquote_plus(provider_node)).parameters["dubbo.tag"] == "gray"
    assert _parse_full_string(unquote_plus(consumer_node)).parameters["dubbo.tag"] == "blue"


async def test_a_reference_of_a_forced_tag_calls_only_the_providers_found_with_that_tag(
    registry_address, greeter_contract, greeter_impl_type, consumer, provider
):
    plain = provider(registry_address, RegistryMode.INTERFACE)
    plain.export(greeter_impl_type("plain"))
    blue = provider(registry_address, RegistryMode.INTERFACE, settings=ProviderConfig(tag="blue"))
    blue.export(greeter_impl_type("blue"))
    tagged = consumer(
        registry_address,
        RegistryMode.INTERFACE,
        tag="blue",
        loadbalance="roundrobin",
        parameters={"dubbo.force.tag": "true"},
    )
    untagged = consumer(registry_address, RegistryMode.INTERFACE)
    tagged_greeter, untagged_greeter = tagged.refer(greeter_contract), untagged.refer(greeter_contract)

    async with plain, blue, tagged, untagged:
        answers = [(await tagged_greeter.greet(StringValue(value="b"))).value for _ in range(4)]
        assert (await untagged_greeter.greet(StringValue(value="b"))).value == "plain: hello b"

    assert answers == ["blue: hello b"] * 4


async def test_an_application_that_does_not_register_leaves_the_registry_alone(
    registry_address, greeter_contract, greeter_impl_type, registry_config, zk
):
    registries = {"zk": registry_config(registry_address, mode=RegistryMode.INTERFACE, register=False)}
    app = Dubbo(
        application=ApplicationConfig(name="greeter-app"),
        registries=registries,
        protocols={"tri": ProtocolConfig(name="tri", host="127.0.0.1", port=0)},
        env_prefix=None,
    )
    app.export(greeter_impl_type())
    caller = Dubbo(
        application=ApplicationConfig(name="caller-app"),
        registries=registries,
        consumer=ConsumerConfig(references={"test.registry.Greeter": ReferenceConfig(check=False)}),
        env_prefix=None,
    )
    caller.refer(greeter_contract)

    async with app, caller, zk(registry_address) as client:
        root = "/" + URL.parse(registry_address).parameters["group"]
        assert await client.children(f"{root}/test.registry.Greeter") == []


async def test_startup_fails_when_a_reference_subscribes_to_none_of_its_registries(
    registry_address, greeter_contract, registry_config
):
    caller = Dubbo(
        application=ApplicationConfig(name="caller-app"),
        registries={"zk": registry_config(registry_address, subscribe=False)},
        env_prefix=None,
    )
    caller.refer(greeter_contract)

    with pytest.raises(ConfigError, match="subscribes to none of its registries"):
        async with caller:
            pass


async def test_a_reference_calls_the_providers_it_names_besides_those_of_its_registries(
    registry_address, exported_urls, greeter_contract, greeter_impl_type, consumer, provider
):
    registered = provider(registry_address, RegistryMode.INTERFACE)
    registered.export(greeter_impl_type("registered"))
    named = Dubbo(protocols={"tri": ProtocolConfig(name="tri", host="127.0.0.1", port=0)}, env_prefix=None)
    named.export(greeter_impl_type("named"))

    async with registered, named:
        url = exported_urls[-1]
        caller = consumer(
            registry_address, RegistryMode.INTERFACE, urls=(str(url),), registries=("zk",), loadbalance="roundrobin"
        )
        greeter = caller.refer(greeter_contract)
        async with caller:
            answers = [(await greeter.greet(StringValue(value="b"))).value for _ in range(2)]

    assert set(answers) == {"registered: hello b", "named: hello b"}


async def test_providers_leave_the_registry_when_they_stop(
    registry_address, consumer_updates, greeter_contract, greeter_impl_type, consumer, provider
):
    app = provider(registry_address, RegistryMode.INTERFACE)
    app.export(greeter_impl_type())
    caller = consumer(registry_address, RegistryMode.INTERFACE, routers=_UPDATES, check=False)
    greeter = caller.refer(greeter_contract)

    async with caller:
        since = len(consumer_updates.snapshots)
        async with app:
            await consumer_updates.wait_for(bool, since=since)
            assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")
            since = len(consumer_updates.snapshots)

        await consumer_updates.wait_for(lambda urls: not urls, since=since)
        with pytest.raises(RpcError, match="UNAVAILABLE"):
            await greeter.greet(StringValue(value="b"))


async def test_a_stopping_provider_announces_it_then_waits_after_leaving_the_registry(
    registry_address, monkeypatch, greeter_impl_type, provider
):
    events = []
    announce, register, unexport = (
        TripleProtocol.announce_shutdown,
        ZookeeperInterfaceRegistry.register,
        ServedExporter.aclose,
    )

    def announce_shutdown(protocol):
        events.append(("announce", anyio.current_time()))
        announce(protocol)

    @asynccontextmanager
    async def registered(registry, url):
        async with register(registry, url):
            yield
        events.append(("unregister", anyio.current_time()))

    async def close_exporter(exporter):
        events.append(("unexport", anyio.current_time()))
        await unexport(exporter)

    monkeypatch.setattr(TripleProtocol, "announce_shutdown", announce_shutdown)
    monkeypatch.setattr(ZookeeperInterfaceRegistry, "register", registered)
    monkeypatch.setattr(ServedExporter, "aclose", close_exporter)
    app = provider(registry_address, RegistryMode.INTERFACE, shutdown=ShutdownConfig(unregister_wait=0.05))
    app.export(greeter_impl_type())

    with anyio.fail_after(5):
        async with app:
            pass

    assert [name for name, _ in events] == ["announce", "unregister", "unexport"]
    # To the nanosecond: exactly the wait on the virtual clock, at least it against a real ZooKeeper.
    assert round(events[2][1] - events[1][1], 9) >= 0.05


@pytest.mark.parametrize(
    ("timeout", "methods", "registered"),
    [
        (0.05, {}, ("50", None)),
        (5, {"Greet": MethodConfig(timeout=0.05)}, ("5000", "50")),
    ],
    ids=["service-timeout", "method-timeout"],
)
async def test_a_consumer_takes_the_provider_timeout_and_its_identity(
    registry_address, timeout, methods, registered, greeter_contract, consumer, provider, zk
):
    release = anyio.Event()
    settings = ServiceConfig(group="g", version="1", timeout=timeout, methods=methods)

    class Slow(greeter_contract):
        async def greet(self, request):
            await release.wait()
            return request

    app = provider(
        registry_address, RegistryMode.INTERFACE, settings=ProviderConfig(services={"test.registry.Greeter": settings})
    )
    app.export(Slow())
    caller = consumer(registry_address, RegistryMode.INTERFACE, group="*", version="1", retries=0)
    greeter = caller.refer(greeter_contract)

    async with app, caller:
        root = "/" + URL.parse(registry_address).parameters["group"]
        async with zk(registry_address) as client:
            [node] = await client.children(f"{root}/test.registry.Greeter/providers")
        with anyio.fail_after(5), pytest.raises(RpcError, match="DEADLINE_EXCEEDED"):
            await greeter.greet(StringValue(value="b"))
        release.set()

    parameters = _parse_full_string(unquote_plus(node)).parameters
    assert (parameters["group"], parameters["version"]) == ("g", "1")
    assert (parameters["timeout"], parameters.get("Greet.timeout")) == registered


@pytest.mark.parametrize("mode", [RegistryMode.INTERFACE, RegistryMode.INSTANCE], ids=["interface", "instance"])
async def test_consumers_attach_the_token_a_provider_registers_and_hear_what_it_deprecates(
    registry_address, mode, caplog, exported_urls, greeter_contract, greeter_impl_type, consumer, provider
):
    service = ServiceConfig(token=True, methods={"Greet": MethodConfig(deprecated=True)})
    app = provider(registry_address, mode, settings=ProviderConfig(services={"test.registry.Greeter": service}))
    app.export(greeter_impl_type())
    caller = consumer(registry_address, mode)
    greeter = caller.refer(greeter_contract)

    with caplog.at_level(logging.WARNING, logger="dubbo.filter.deprecated"):
        async with app, caller:
            url = next(url for url in exported_urls if url.path == "test.registry.Greeter")
            direct = Dubbo(env_prefix=None)
            stranger = direct.refer(greeter_contract, url=str(url.replace(parameters={})))
            async with direct:
                assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")
                assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")
                with pytest.raises(RpcError, match="PERMISSION_DENIED"):
                    await stranger.greet(StringValue(value="b"))

    assert [record.getMessage() for record in caplog.records] == [
        f"Calling test.registry.Greeter.Greet, which its provider at 127.0.0.1:{url.port} deprecates"
    ]


async def test_providers_that_leave_give_their_connections_back(
    registry_address, monkeypatch, greeter_contract, greeter_impl_type, consumer, provider, zk
):
    closed = anyio.Event()
    addresses = []
    close = AioH2Client.aclose

    async def recording(client):
        await close(client)
        addresses.append((client.url.host, client.url.port))
        closed.set()

    monkeypatch.setattr(AioH2Client, "aclose", recording)
    app = provider(registry_address, RegistryMode.INTERFACE)
    app.export(greeter_impl_type())
    caller = consumer(registry_address, RegistryMode.INTERFACE)
    greeter = caller.refer(greeter_contract)

    async with app, caller:
        assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")
        root = "/" + URL.parse(registry_address).parameters["group"]
        async with zk(registry_address) as client:
            parent = f"{root}/test.registry.Greeter/providers"
            [node] = await client.children(parent)
            await client.delete(f"{parent}/{node}")

        with anyio.fail_after(5):
            await closed.wait()
        url = _parse_full_string(unquote_plus(node))
        assert addresses == [(url.host, url.port)]


async def test_a_call_running_when_its_provider_stops_still_completes(
    registry_address, consumer_updates, monkeypatch, greeter_contract, consumer, provider, zk
):
    started, release, ready, stop, closing = anyio.Event(), anyio.Event(), anyio.Event(), anyio.Event(), anyio.Event()
    results = []
    close = ServedExporter.aclose

    async def observe(exporter):
        closing.set()
        await close(exporter)

    monkeypatch.setattr(ServedExporter, "aclose", observe)

    class Held(greeter_contract):
        async def greet(self, request):
            started.set()
            await release.wait()
            return StringValue(value=f"held {request.value}")

    app = provider(registry_address, RegistryMode.INTERFACE)
    app.export(Held())
    caller = consumer(registry_address, RegistryMode.INTERFACE, routers=_UPDATES, check=False, timeout=5.0)
    greeter = caller.refer(greeter_contract)

    async def serve():
        async with app:
            ready.set()
            await stop.wait()

    async def call():
        results.append(await greeter.greet(StringValue(value="hold")))

    with anyio.fail_after(5):
        async with caller, anyio.create_task_group() as tasks:
            since = len(consumer_updates.snapshots)
            tasks.start_soon(serve)
            await ready.wait()
            await consumer_updates.wait_for(bool, since=since)
            tasks.start_soon(call)
            await started.wait()
            root = "/" + URL.parse(registry_address).parameters["group"]
            async with (
                zk(registry_address) as client,
                client.watch_children(f"{root}/test.registry.Greeter/providers") as nodes,
            ):
                assert await anext(nodes)
                stop.set()
                await _until(nodes, lambda children: children == [])
                await closing.wait()
                release.set()

    assert results == [StringValue(value="held hold")]


# Windows refuses the connection after its own retries, in real time.
@pytest.mark.real_clock
async def test_a_cancelled_application_still_stops_serving_and_leaves_the_registry(
    registry_address, greeter_impl_type, provider, zk
):
    app = provider(registry_address, RegistryMode.INTERFACE)
    app.export(greeter_impl_type())
    parent = "/" + URL.parse(registry_address).parameters["group"] + "/test.registry.Greeter/providers"

    with anyio.CancelScope() as cancelled:
        async with app:
            async with zk(registry_address) as client:
                [node] = await client.children(parent)
            address = _parse_full_string(unquote_plus(node))
            cancelled.cancel()
            await anyio.sleep_forever()

    with pytest.raises(OSError, match="connection attempts failed"):
        async with await anyio.connect_tcp(address.host, address.port):
            pass
    async with zk(registry_address) as client:
        assert await client.children(parent) == []


async def test_a_protocol_first_used_after_start_closes_with_the_application(
    registry_address, monkeypatch, consumer_updates, greeter_contract, greeter_impl_type, consumer, provider
):
    opened, closed = set(), set()
    init, close = TripleProtocol.__init__, TripleProtocol.aclose

    def recording_init(protocol, **kwargs):
        opened.add(id(protocol))
        init(protocol, **kwargs)

    async def recording_close(protocol):
        await close(protocol)
        closed.add(id(protocol))

    monkeypatch.setattr(TripleProtocol, "__init__", recording_init)
    monkeypatch.setattr(TripleProtocol, "aclose", recording_close)
    caller = consumer(registry_address, RegistryMode.INTERFACE, routers=_UPDATES, check=False)
    greeter = caller.refer(greeter_contract)
    app = provider(registry_address, RegistryMode.INTERFACE)
    app.export(greeter_impl_type())

    async with caller:
        assert opened == set()
        since = len(consumer_updates.snapshots)
        async with app:
            await consumer_updates.wait_for(bool, since=since)
            assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")

    assert len(opened) == 2
    assert closed == opened


@pytest.mark.parametrize("mode", [RegistryMode.INTERFACE, RegistryMode.INSTANCE], ids=["interface", "instance"])
async def test_the_override_rules_of_providers_change_what_they_register(
    registry_address, mode, greeter_impl_type, config_center, provider, zk
):
    root = "/" + URL.parse(registry_address).parameters["group"]
    rule = f"{root}/config/dubbo/greeter-app.configurators"
    app = provider(
        registry_address, mode, config_center=config_center(registry_address), metadata_type=MetadataType.REMOTE
    )
    app.export(greeter_impl_type())

    async with app, zk(registry_address) as client, _registered_weights(client, root, mode) as weights:
        assert await anext(weights) is None
        await client.set(
            rule,
            b"scope: application\nkey: greeter-app\nconfigs:\n  - {side: provider, addresses: ['127.0.0.1'], parameters: {weight: 50}}\n  - {side: provider, addresses: ['10.9.9.9'], parameters: {weight: 1}}\n  - {side: consumer, parameters: {weight: 2}}\n",
        )
        assert await _until(weights, lambda value: value == "50") == "50"
        await client.delete(rule)
        assert await _until(weights, lambda value: value is None) is None


@pytest.mark.parametrize("mode", [RegistryMode.INTERFACE, RegistryMode.INSTANCE], ids=["interface", "instance"])
async def test_rules_that_change_in_quick_succession_leave_the_one_registration_of_the_last(
    registry_address, mode, greeter_impl_type, config_center, provider, zk
):
    root = "/" + URL.parse(registry_address).parameters["group"]
    rule = f"{root}/config/dubbo/greeter-app.configurators"
    registered = f"{root}/test.registry.Greeter/providers" if mode is RegistryMode.INTERFACE else f"{root}/greeter-app"
    app = provider(
        registry_address, mode, config_center=config_center(registry_address), metadata_type=MetadataType.REMOTE
    )
    app.export(greeter_impl_type())

    async with app, zk(registry_address) as client, _registered_weights(client, root, mode) as weights:
        assert await anext(weights) is None
        for weight in range(1, 31):
            configs = f"configs: [{{side: provider, parameters: {{weight: {weight}}}}}]"
            await client.set(rule, f"scope: application\nkey: greeter-app\n{configs}\n".encode())
        assert await _until(weights, lambda value: value == "30") == "30"
        # Whatever a registration under way leaves behind has gone by now.
        await anyio.sleep(0.5)

        assert len(await client.children(registered)) == 1


@pytest.mark.parametrize("mode", [RegistryMode.INTERFACE, RegistryMode.INSTANCE], ids=["interface", "instance"])
@pytest.mark.parametrize("side", ["provider", "consumer"])
async def test_calls_keep_succeeding_while_override_rules_swap_the_weights_of_providers(
    registry_address,
    mode,
    side,
    greeter_contract,
    greeter_impl_type,
    config_center,
    registry_config,
    consumer_updates,
    zk,
):
    # A rule for the providers belongs to their application, one for consumers to that of the consumer.
    owner = "greeter-app" if side == "provider" else "caller-app"
    rule = "/" + URL.parse(registry_address).parameters["group"] + f"/config/dubbo/{owner}.configurators"
    ports = _free_ports(4)
    apps = [
        Dubbo(
            application=ApplicationConfig(name="greeter-app"),
            registries={"zk": registry_config(registry_address, mode=mode)},
            protocols={"tri": ProtocolConfig(name="tri", host="127.0.0.1", port=port)},
            config_center=config_center(registry_address),
            shutdown=ShutdownConfig(unregister_wait=0),
            env_prefix=None,
        )
        for port in ports
    ]
    for app in apps:
        app.export(greeter_impl_type())
    caller = Dubbo(
        application=ApplicationConfig(name="caller-app"),
        registries={"zk": registry_config(registry_address, mode=mode)},
        config_center=config_center(registry_address),
        consumer=ConsumerConfig(references={"test.registry.Greeter": ReferenceConfig(routers=_UPDATES, check=False)}),
        env_prefix=None,
    )
    greeter = caller.refer(greeter_contract)
    stop = anyio.Event()
    calls, errors = [0], []

    async def call():
        while not stop.is_set():
            try:
                await greeter.greet(StringValue(value="b"))
            except RpcError as error:
                errors.append(error)
            calls[0] += 1

    def weights(urls):
        return {url.port: url.parameters.get("weight") for url in urls}

    with anyio.fail_after(30):
        async with AsyncExitStack() as stack:
            for app in apps:
                await stack.enter_async_context(app)
            await stack.enter_async_context(caller)
            client = await stack.enter_async_context(zk(registry_address))
            await consumer_updates.wait_for(lambda urls: len(urls) == len(ports))
            since = len(consumer_updates.snapshots)
            async with anyio.create_task_group() as tasks:
                for _ in range(16):
                    tasks.start_soon(call)
                for idle in (ports[0::2], ports[1::2]) * 4:
                    changed = len(consumer_updates.snapshots)
                    addresses = ", ".join(f"'127.0.0.1:{port}'" for port in idle)
                    await client.set(
                        rule,
                        f"scope: application\nkey: {owner}\nconfigs: [{{side: {side}, providerAddresses: [{addresses}], parameters: {{weight: 0}}}}]\n".encode(),
                    )
                    expected = {port: "0" if port in idle else None for port in ports}
                    await consumer_updates.wait_for(
                        lambda urls, expected=expected: weights(urls) == expected, since=changed
                    )
                    # Calls go on under the new weights before they swap again.
                    until = calls[0] + 64
                    while calls[0] < until:
                        await anyio.sleep(0)
                stop.set()
            seen = consumer_updates.snapshots[since:]

    assert [len(urls) for urls in seen if len(urls) != len(ports)] == []
    assert calls[0] > 0
    assert errors == []


async def test_an_override_rule_of_consumers_makes_a_running_reference_sticky(
    registry_address, greeter_contract, greeter_impl_type, config_center, registry_config, consumer_updates, zk
):
    rule = "/" + URL.parse(registry_address).parameters["group"] + "/config/dubbo/caller-app.configurators"
    apps = [
        Dubbo(
            application=ApplicationConfig(name="greeter-app"),
            registries={"zk": registry_config(registry_address, mode=RegistryMode.INTERFACE)},
            protocols={"tri": ProtocolConfig(name="tri", host="127.0.0.1", port=0)},
            shutdown=ShutdownConfig(unregister_wait=0),
            env_prefix=None,
        )
        for _ in range(2)
    ]
    for name, app in zip("ab", apps, strict=True):
        app.export(greeter_impl_type(name))
    caller = Dubbo(
        application=ApplicationConfig(name="caller-app"),
        registries={"zk": registry_config(registry_address, mode=RegistryMode.INTERFACE)},
        config_center=config_center(registry_address),
        consumer=ConsumerConfig(
            references={"test.registry.Greeter": ReferenceConfig(routers=_UPDATES, loadbalance="roundrobin")}
        ),
        env_prefix=None,
    )
    greeter = caller.refer(greeter_contract)

    async def answers() -> set[str]:
        return {(await greeter.greet(StringValue(value="b"))).value for _ in range(4)}

    with anyio.fail_after(30):
        async with AsyncExitStack() as stack:
            for app in apps:
                await stack.enter_async_context(app)
            await stack.enter_async_context(caller)
            client = await stack.enter_async_context(zk(registry_address))
            await consumer_updates.wait_for(lambda urls: len(urls) == 2)
            before = await answers()
            await client.set(
                rule,
                b"scope: application\nkey: caller-app\nconfigs: [{side: consumer, parameters: {sticky: 'true'}}]\n",
            )
            await consumer_updates.wait_for(lambda urls: [url.parameters.get("sticky") for url in urls] == ["true"] * 2)
            after = await answers()

    assert (len(before), len(after)) == (2, 1)


def _free_ports(count):
    sockets = [socket.socket() for _ in range(count)]
    try:
        for each in sockets:
            each.bind(("127.0.0.1", 0))
        return [each.getsockname()[1] for each in sockets]
    finally:
        for each in sockets:
            each.close()


async def test_the_override_rules_of_providers_change_the_filters_they_serve_through(
    registry_address, caplog, greeter_contract, greeter_impl_type, consumer, provider, zk
):
    root = "/" + URL.parse(registry_address).parameters["group"]
    rule = f"{root}/config/dubbo/greeter-app.configurators"
    app = provider(registry_address, RegistryMode.INTERFACE)
    app.export(greeter_impl_type())
    caller = consumer(registry_address, RegistryMode.INTERFACE, retries=0)
    greeter = caller.refer(greeter_contract)

    async with (
        app,
        caller,
        zk(registry_address) as client,
        client.watch_children(f"{root}/test.registry.Greeter/providers") as nodes,
    ):

        async def registered_tps(value):
            return await _until(
                nodes,
                lambda values: (
                    len(values) == 1 and _parse_full_string(unquote_plus(values[0])).parameters.get("tps") == value
                ),
            )

        async def configure(parameters):
            await client.set(rule, b"scope: application\nkey: greeter-app\nconfigs:\n" + parameters)

        assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")
        await configure(b"  - {side: provider, parameters: {tps: 1, tps.interval: 60000}}\n")
        await registered_tps("1")
        assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")
        with pytest.raises(RpcError, match="UNAVAILABLE"):
            await greeter.greet(StringValue(value="b"))

        await client.delete(rule)
        await registered_tps(None)
        assert [await greeter.greet(StringValue(value="b")) for _ in range(2)] == [StringValue(value="a: hello b")] * 2

        with caplog.at_level(logging.WARNING, logger="dubbo.application"):
            await configure(b"  - {side: provider, parameters: {tps: many}}\n")
            await registered_tps("many")

        assert any("Cannot apply the override rules" in record.getMessage() for record in caplog.records)
        assert [await greeter.greet(StringValue(value="b")) for _ in range(2)] == [StringValue(value="a: hello b")] * 2


async def test_local_metadata_serves_only_the_revision_the_instance_registers(
    registry_address, greeter_impl_type, config_center, provider, zk
):
    from dubbo.metadata.service.v2 import MetadataRequest, MetadataServiceV2

    root = "/" + URL.parse(registry_address).parameters["group"]
    app = provider(
        registry_address, RegistryMode.INSTANCE, config_center=config_center(registry_address), metadata_type="local"
    )
    app.export(greeter_impl_type())

    async with app, zk(registry_address) as registry:
        [instance_id] = await registry.children(f"{root}/greeter-app")
        path = f"{root}/greeter-app/{instance_id}"
        # The MetadataService follows the services it describes.
        greeter_url, _, url = app.exported_urls
        assert (greeter_url.path, url.path) == ("test.registry.Greeter", "org.apache.dubbo.metadata.MetadataServiceV2")
        client = Dubbo(env_prefix=None)
        service = client.refer(MetadataServiceV2, url=str(url))

        async with client, registry.watch(path) as snapshots:
            with anyio.fail_after(5):
                first = json.loads(await anext(snapshots))["payload"]["metadata"]["dubbo.metadata.revision"]
                assert (await service.get_metadata_info(MetadataRequest(revision=first))).version == first

                await registry.set(
                    f"{root}/config/dubbo/greeter-app.configurators",
                    b"scope: application\nkey: greeter-app\nconfigs: [{side: provider, parameters: {weight: 50}}]\n",
                )
                data = await _until(
                    snapshots,
                    lambda data: (
                        bool(data) and json.loads(data)["payload"]["metadata"]["dubbo.metadata.revision"] != first
                    ),
                )
                current = json.loads(data)["payload"]["metadata"]["dubbo.metadata.revision"]
                await anyio.wait_all_tasks_blocked()

                assert (await service.get_metadata_info(MetadataRequest(revision=current))).version == current

                async def read_first_until_dropped() -> None:
                    while True:
                        await service.get_metadata_info(MetadataRequest(revision=first))
                        await anyio.sleep(0.01)

                # The provider drops the old revision once the registration that replaced it returns.
                with pytest.raises(RpcError, match="NOT_FOUND"):
                    await read_first_until_dropped()


async def test_local_metadata_over_tri_also_serves_the_version_older_consumers_know(
    registry_address, greeter_impl_type, provider, zk
):
    from dubbo.metadata.service.v1 import MetadataServiceV1

    root = "/" + URL.parse(registry_address).parameters["group"]
    app = provider(registry_address, RegistryMode.INSTANCE, metadata_type="local")
    app.export(greeter_impl_type())

    async with app, zk(registry_address) as registry:
        [instance_id] = await registry.children(f"{root}/greeter-app")
        async with registry.watch(f"{root}/greeter-app/{instance_id}") as snapshots:
            node = json.loads(await anext(snapshots))["payload"]["metadata"]
        published = json.loads(node["dubbo.metadata-service.url-params"])

        # A consumer that knows MetadataServiceV2 learns it from meta-v; one that does not calls what is published.
        assert node["meta-v"] == "2.0.0"
        paths = [url.path for url in app.exported_urls[1:]]
        assert paths == ["org.apache.dubbo.metadata.MetadataService", "org.apache.dubbo.metadata.MetadataServiceV2"]
        assert (published["protocol"], published["version"]) == ("tri", "1.0.0")
        client = Dubbo(env_prefix=None)
        service = client.refer(MetadataServiceV1, url=str(app.exported_urls[1]))
        async with client:
            info = await service.get_metadata_info(node["dubbo.metadata.revision"])

        assert info is not None
        assert [each.name for each in (info.services or {}).values()] == ["test.registry.Greeter"]


@pytest.mark.parametrize(("protocol", "version"), [("tri", "2.0.0"), ("dubbo", "1.0.0")])
async def test_local_metadata_uses_its_own_protocol_and_port(
    registry_address, protocol, version, greeter_contract, greeter_impl_type, consumer, provider, zk
):
    [port] = _free_ports(1)
    app = provider(
        registry_address,
        RegistryMode.INSTANCE,
        metadata_service_protocol=protocol,
        metadata_service_port=port,
        only_use_metadata_v2=protocol == "tri",
    )
    app.export(greeter_impl_type())
    caller = consumer(registry_address, RegistryMode.INSTANCE)
    greeter = caller.refer(greeter_contract)
    root = "/" + URL.parse(registry_address).parameters["group"]
    async with app, caller, zk(registry_address) as registry:
        assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")
        business, metadata = app.exported_urls
        assert business.port != port
        assert (metadata.protocol, metadata.port) == (protocol, port)
        [instance] = await registry.children(f"{root}/greeter-app")
        node = json.loads(await registry.get(f"{root}/greeter-app/{instance}") or b"")["payload"]["metadata"]
        published = json.loads(node["dubbo.metadata-service.url-params"])
        assert node["meta-v"] == version
        assert (published["protocol"], published["version"], published["port"]) == (protocol, version, str(port))
        assert json.loads(node["dubbo.endpoints"]) == [{"port": business.port, "protocol": "tri"}]


async def test_a_failure_to_register_what_the_rules_change_is_tried_again(
    registry_address, monkeypatch, caplog, greeter_impl_type, config_center, provider, zk
):
    root = "/" + URL.parse(registry_address).parameters["group"]
    register = ZookeeperInterfaceRegistry.register
    calls = 0

    @asynccontextmanager
    async def failing_once(registry, url):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("registry unreachable")
        async with register(registry, url):
            yield

    monkeypatch.setattr(ZookeeperInterfaceRegistry, "register", failing_once)
    monkeypatch.setattr(dubbo.registry.provider, "backoff", lambda: itertools.repeat(0))
    app = provider(registry_address, RegistryMode.INTERFACE, config_center=config_center(registry_address))
    app.export(greeter_impl_type())

    async with (
        app,
        zk(registry_address) as client,
        _registered_weights(client, root, RegistryMode.INTERFACE) as weights,
    ):
        assert await anext(weights) is None
        await client.set(
            f"{root}/config/dubbo/greeter-app.configurators",
            b"scope: application\nkey: greeter-app\nconfigs: [{side: provider, parameters: {weight: 50}}]\n",
        )
        assert await _until(weights, lambda value: value == "50") == "50"

    assert calls == 3
    assert "Cannot register the services as their override rules changed" in caplog.text


@pytest.mark.parametrize(
    ("metadata_type", "metadata_service"),
    [(MetadataType.LOCAL, ("2.0.0", "tri")), (MetadataType.REMOTE, (None, None))],
    ids=["local", "remote"],
)
async def test_a_consumer_calls_a_provider_found_by_application(
    registry_address, metadata_type, metadata_service, greeter_contract, greeter_impl_type, consumer, provider, zk
):
    app = provider(registry_address, RegistryMode.INSTANCE, metadata_type=metadata_type)
    app.export(greeter_impl_type())
    caller = consumer(registry_address, RegistryMode.INSTANCE)
    greeter = caller.refer(greeter_contract)

    async with app, caller:
        assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")

        root = "/" + URL.parse(registry_address).parameters["group"]
        async with zk(registry_address) as client:
            [instance_id] = await client.children(f"{root}/greeter-app")
            node = json.loads(await client.get(f"{root}/greeter-app/{instance_id}") or b"")
            mapping = await client.get(f"{root}/mapping/test.registry.Greeter")
            assert await client.children(f"{root}/test.registry.Greeter") == []

    metadata = node["payload"]["metadata"]
    assert instance_id == f"127.0.0.1:{node['port']}"
    assert mapping == b"greeter-app"
    assert metadata["dubbo.metadata.storage-type"] == str(metadata_type)
    assert json.loads(metadata["dubbo.endpoints"]) == [{"port": node["port"], "protocol": "tri"}]
    service_params = json.loads(metadata.get("dubbo.metadata-service.url-params", "{}"))
    assert (metadata.get("meta-v"), service_params.get("protocol")) == metadata_service


@dubbo.service("test.registry.Hello")
class _Hello(typing.Protocol):
    async def hello(self, name: str) -> str: ...


class _HelloImpl(_Hello):
    async def hello(self, name: str) -> str:
        return f"hello {name}"


@pytest.mark.parametrize("mode", [RegistryMode.INSTANCE, RegistryMode.INTERFACE])
@pytest.mark.parametrize(("primary", "extra"), [("dubbo", "tri"), ("tri", "dubbo")])
async def test_a_shared_port_uses_the_preference_unless_the_reference_selects_a_protocol(
    registry_address, registry_config, consumer, consumer_updates, primary, extra, mode
):
    app = Dubbo(
        application=ApplicationConfig(name="shared-port"),
        registries={"zk": registry_config(registry_address, mode=mode, simplified=True)},
        protocols={primary: ProtocolConfig(host="127.0.0.1", port=0, ext_protocol=extra, preferred_protocol=extra)},
        shutdown=ShutdownConfig(unregister_wait=0),
        env_prefix=None,
    )
    app.export(_HelloImpl())
    async with app:
        business = [url for url in app.exported_urls if url.path == "test.registry.Hello"]
        assert {url.protocol for url in business} == {"tri", "dubbo"}
        assert len({url.port for url in business}) == 1
        for protocol in (None, primary, extra):
            start = len(consumer_updates.snapshots)
            caller = consumer(registry_address, mode)
            hello = caller.refer(
                _Hello, config=ReferenceConfig(protocol=protocol, serialization="hessian2", routers=_UPDATES)
            )
            async with caller:
                assert await hello.hello("shared") == "hello shared"
                candidates = [snapshot for snapshot in consumer_updates.snapshots[start:] if snapshot]
                assert [[url.protocol for url in snapshot] for snapshot in candidates] == [[protocol or extra]]


@pytest.mark.parametrize(("protocol", "client_type"), [("tri", AioH2Client), ("dubbo", DubboClient)])
async def test_lazy_and_eager_connections_are_separate(protocol, client_type, monkeypatch):
    app = Dubbo(protocols={protocol: ProtocolConfig(name=protocol, host="127.0.0.1", port=0)}, env_prefix=None)
    app.export(_HelloImpl(), config=ServiceConfig(serialization="hessian2"))
    attempts = []
    connect = client_type._open_connection

    async def record(self):
        attempts.append(self)
        return await connect(self)

    monkeypatch.setattr(client_type, "_open_connection", record)
    async with app:
        [url] = app.exported_urls
        caller = Dubbo(consumer=ConsumerConfig(lazy=True), env_prefix=None)
        eager = caller.refer(_Hello, url=str(url), name="eager", config=ReferenceConfig(lazy=False))
        lazy = caller.refer(_Hello, url=str(url), name="lazy")
        async with caller:
            assert await eager.hello("e") == "hello e"
            assert len(attempts) == 1
            assert await lazy.hello("l") == "hello l"
            assert len(attempts) == 2


async def test_a_failed_deferred_check_can_be_retried_after_the_provider_starts():
    [port] = _free_ports(1)
    caller = Dubbo(
        consumer=ConsumerConfig(init=False, check_reference_timeout=0.2, serialization="hessian2"), env_prefix=None
    )
    service = caller.refer(_Hello, url=f"tri://127.0.0.1:{port}")
    app = Dubbo(protocols={"tri": ProtocolConfig(host="127.0.0.1", port=port)}, env_prefix=None)
    app.export(_HelloImpl(), config=ServiceConfig(serialization="hessian2"))
    async with caller:
        with pytest.raises(RpcError, match="no provider"):
            await service.hello("absent")
        async with app:
            assert await service.hello("again") == "hello again"


@pytest.mark.parametrize("tls", [False, True])
async def test_a_shared_listener_serves_both_protocols_and_can_rebind_after_an_error(tls):
    certificates = Path(__file__).resolve().parents[2] / "certificates"
    server = TLSConfig(certfile=certificates / "localhost-cert.pem", keyfile=certificates / "localhost-key.pem")
    client = TLSConfig(cafile=certificates / "localhost-cert.pem", server_hostname="localhost")
    [port] = _free_ports(1)
    settings = ProtocolConfig(host="127.0.0.1", port=port, ext_protocol="dubbo")
    app = Dubbo(protocols={"tri": settings}, tls=server if tls else None, env_prefix=None)
    app.export(_HelloImpl())

    async def serve():
        async with app:
            caller = Dubbo(tls=client if tls else None, env_prefix=None)
            services = [caller.refer(_Hello, name=url.protocol, url=str(url)) for url in app.exported_urls]
            async with caller:
                assert [await service.hello("direct") for service in services] == ["hello direct"] * 2
            raise RuntimeError("leave")

    with pytest.raises(RuntimeError, match="leave"):
        await serve()
    again = Dubbo(protocols={"tri": settings}, tls=server if tls else None, env_prefix=None)
    again.export(_HelloImpl())
    async with again:
        assert [url.port for url in again.exported_urls] == [port, port]


@pytest.mark.nacos
@pytest.mark.parametrize("mode", [RegistryMode.INTERFACE, RegistryMode.INSTANCE])
async def test_a_shared_port_is_reachable_through_nacos(nacos, registry_config, mode):
    namespace = uuid.uuid4().hex
    registry = registry_config(f"nacos://{nacos}?namespace={namespace}&group={namespace}", mode=mode)
    app = Dubbo(
        application=ApplicationConfig(name="shared-app"),
        registries={"center": registry},
        protocols={"dubbo": ProtocolConfig(host="127.0.0.1", port=0, ext_protocol="tri", preferred_protocol="tri")},
        shutdown=ShutdownConfig(unregister_wait=0),
        env_prefix=None,
    )
    app.export(_HelloImpl())
    caller = Dubbo(application=ApplicationConfig(name="caller"), registries={"center": registry}, env_prefix=None)
    services = [
        caller.refer(_Hello, name=scheme, config=ReferenceConfig(protocol=scheme, serialization="hessian2"))
        for scheme in ("tri", "dubbo")
    ]
    async with app, caller:
        assert [await service.hello("nacos") for service in services] == ["hello nacos"] * 2


@pytest.mark.parametrize("mode", list(RegistryMode))
async def test_a_triple_reference_only_calls_triple_on_a_dual_protocol_service(
    registry_address, registry_config, consumer, consumer_updates, mode
):
    app = Dubbo(
        application=ApplicationConfig(name="hello-app"),
        registries={"zk": registry_config(registry_address, mode=mode)},
        protocols={name: ProtocolConfig(host="127.0.0.1", port=0) for name in ("dubbo", "tri")},
        shutdown=ShutdownConfig(unregister_wait=0),
        env_prefix=None,
    )
    app.export(_HelloImpl(), config=ServiceConfig(serialization="hessian2"))
    caller = consumer(registry_address, mode)
    reference = ReferenceConfig(
        protocol="tri",
        serialization="hessian2",
        loadbalance="roundrobin",
        routers=_UPDATES,
        urls=("dubbo://127.0.0.1:1",),
        registries=("zk",),
    )
    hello = caller.refer(_Hello, config=reference)

    async with app, caller:
        assert [await hello.hello("b") for _ in range(10)] == ["hello b"] * 10
        protocols = [[url.protocol for url in snapshot] for snapshot in consumer_updates.snapshots if snapshot]

    assert protocols == [["tri"]] * (2 if mode == RegistryMode.ALL else 1)


async def test_a_reference_reports_the_protocol_when_only_other_protocols_were_discovered(
    registry_address, greeter_impl_type, greeter_contract, provider, consumer
):
    app = provider(registry_address, RegistryMode.ALL)
    app.export(greeter_impl_type())
    caller = consumer(registry_address, RegistryMode.ALL, protocol="dubbo")
    caller.refer(greeter_contract)

    async with app:
        with pytest.raises(RpcError, match=r"Greeter.*requires protocol 'dubbo'"):
            async with caller:
                pytest.fail("only tri is registered")


@dubbo.service("test.registry.Greeter")
class _ObjectGreeter(typing.Protocol):
    @dubbo.method("Greet")
    async def greet(self, name: str) -> str: ...


@pytest.mark.parametrize(
    ("serialization", "reason"),
    [(None, r'Greet.*protobuf.*serialization="hessian2"'), ("missing", r"Greet.*unknown extension 'missing'")],
    ids=["implicit-protobuf", "missing-format"],
)
async def test_startup_reports_why_discovered_triple_providers_cannot_carry_the_contract(
    registry_address, provider, consumer, greeter_impl_type, serialization, reason
):
    app = provider(registry_address, RegistryMode.INSTANCE)
    # A Triple provider that publishes no serialization leaves it to the consumer.
    app.export(greeter_impl_type())
    caller = consumer(registry_address, RegistryMode.INSTANCE)
    caller.refer(_ObjectGreeter, config=ReferenceConfig(protocol="tri", serialization=serialization))

    async with app:
        with pytest.raises(RpcError, match=rf"Greeter.*rejected providers over tri.*{reason}"):
            async with caller:
                pass


@dubbo.service("api.Hello", java_interface="com.acme.Hello")
class _ProtoHello(typing.Protocol):
    async def hello(self, request: StringValue) -> StringValue: ...


class _ProtoHelloImpl(_ProtoHello):
    async def hello(self, request: StringValue) -> StringValue:
        return request


@pytest.mark.parametrize("mode", [RegistryMode.INTERFACE, RegistryMode.INSTANCE])
@pytest.mark.parametrize(
    ("settings", "path"),
    [
        (ProviderConfig(), "api.Hello"),
        (ProviderConfig(use_java_package_as_path=True), "com.acme.Hello"),
        (ProviderConfig(context_path="/v1/", services={"api.Hello": ServiceConfig(path="custom")}), "v1/custom"),
    ],
)
async def test_the_java_and_protobuf_names_of_a_provider_give_one_balancing_candidate(
    registry_address, provider, consumer, consumer_updates, mode, settings, path
):
    app = provider(registry_address, mode, settings=settings)
    app.export(_ProtoHelloImpl())
    caller = consumer(registry_address, mode)
    hello = caller.refer(_ProtoHello, config=ReferenceConfig(routers=_UPDATES))

    async with app, caller:
        assert await hello.hello(StringValue(value="b")) == StringValue(value="b")
        assert app.exported_urls[0].path == path
        assert [[url.path for url in snapshot] for snapshot in consumer_updates.snapshots if snapshot] == [[path]]


@pytest.mark.parametrize("protocol", ["tri", "dubbo"])
@pytest.mark.parametrize("mode", [RegistryMode.INTERFACE, RegistryMode.INSTANCE])
async def test_discovery_and_direct_calls_use_the_custom_service_path(
    registry_address, registry_config, consumer, mode, protocol
):
    app = Dubbo(
        application=ApplicationConfig(name="hello-app"),
        registries={"zk": registry_config(registry_address, mode=mode, simplified=True)},
        protocols={protocol: ProtocolConfig(host="127.0.0.1", port=0, context_path="api")},
        provider=ProviderConfig(context_path="unused"),
        shutdown=ShutdownConfig(unregister_wait=0),
        env_prefix=None,
    )
    app.export(_HelloImpl(), config=ServiceConfig(path="/v1/hello/", serialization="hessian2"))
    caller = consumer(registry_address, mode)
    hello = caller.refer(_Hello, config=ReferenceConfig(protocol=protocol, serialization="hessian2"))
    async with app, caller:
        exported = app.exported_urls[0]
        assert exported.path == "api/v1/hello"
        assert await hello.hello("registry") == "hello registry"
        direct = Dubbo(env_prefix=None)
        direct_hello = direct.refer(_Hello, url=str(exported))
        async with direct:
            assert await direct_hello.hello("direct") == "hello direct"


@pytest.fixture
def instance_app(registry_config):
    def create(address: str, name: str, *, protocols=None, tls: TLSConfig | None = None) -> Dubbo:
        return Dubbo(
            application=ApplicationConfig(name=name, metadata_type=MetadataType.LOCAL),
            registries={"zk": registry_config(address, mode=RegistryMode.INSTANCE)},
            protocols=protocols,
            tls=tls,
            shutdown=ShutdownConfig(unregister_wait=0),
            env_prefix=None,
        )

    return create


@pytest.fixture
def instance_metadata(zk):
    async def read(address: str, app: str) -> dict[str, str]:
        root = "/" + URL.parse(address).parameters["group"]
        async with zk(address) as client:
            [instance_id] = await client.children(f"{root}/{app}")
            return json.loads(await client.get(f"{root}/{app}/{instance_id}") or b"")["payload"]["metadata"]

    return read


async def test_a_provider_served_only_over_dubbo_serves_its_metadata_through_the_metadata_service_1_0_0(
    registry_address,
    instance_app,
    instance_metadata,
):
    app = instance_app(
        registry_address, "hello-app", protocols={"dubbo": ProtocolConfig(name="dubbo", host="127.0.0.1", port=0)}
    )
    app.export(_HelloImpl())
    caller = instance_app(registry_address, "caller-app")
    hello = caller.refer(_Hello)

    async with app, caller:
        assert await hello.hello("b") == "hello b"
        metadata = await instance_metadata(registry_address, "hello-app")

    assert metadata["meta-v"] == "1.0.0"
    assert json.loads(metadata["dubbo.metadata-service.url-params"])["protocol"] == "dubbo"


async def test_local_metadata_shares_a_triple_server_tuned_by_its_protocol(
    registry_address, greeter_contract, greeter_impl_type, instance_app, consumer
):
    tuned = TripleConfig(max_receive_message_size=8 << 20, max_concurrent_streams=50)
    app = instance_app(
        registry_address,
        "greeter-app",
        protocols={"tri": ProtocolConfig(name="tri", host="127.0.0.1", port=0, triple=tuned)},
    )
    app.export(greeter_impl_type())
    caller = consumer(registry_address, RegistryMode.INSTANCE)
    greeter = caller.refer(greeter_contract)

    async with app, caller:
        assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")


async def test_a_consumer_reads_local_metadata_over_tls_as_it_calls(
    registry_address, greeter_contract, greeter_impl_type, instance_app
):
    certificates = Path(__file__).resolve().parents[2] / "certificates"
    server = TLSConfig(certfile=certificates / "localhost-cert.pem", keyfile=certificates / "localhost-key.pem")
    client = TLSConfig(cafile=certificates / "localhost-cert.pem", server_hostname="localhost")
    app = instance_app(
        registry_address,
        "greeter-app",
        protocols={"tri": ProtocolConfig(name="tri", host="127.0.0.1", port=0)},
        tls=server,
    )
    app.export(greeter_impl_type())
    caller = instance_app(registry_address, "caller-app", tls=client)
    greeter = caller.refer(greeter_contract)

    async with app, caller:
        assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")


async def test_all_registers_both_ways_and_consumers_discover_instances(
    registry_address, greeter_contract, greeter_impl_type, consumer, provider, zk
):
    app = provider(registry_address, RegistryMode.ALL)
    app.export(greeter_impl_type())
    caller = consumer(registry_address, RegistryMode.ALL)
    greeter = caller.refer(greeter_contract)

    async with app, caller:
        assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")

        root = "/" + URL.parse(registry_address).parameters["group"]
        async with zk(registry_address) as client:
            assert len(await client.children(f"{root}/test.registry.Greeter/providers")) == 1
            assert len(await client.children(f"{root}/greeter-app")) == 1


async def test_an_all_consumer_also_calls_providers_registered_by_interface_only(
    registry_address, greeter_contract, greeter_impl_type, consumer, provider
):
    app = provider(registry_address, RegistryMode.INTERFACE)
    app.export(greeter_impl_type())
    caller = consumer(registry_address, RegistryMode.ALL)
    greeter = caller.refer(greeter_contract)

    async with app, caller:
        assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")


async def test_references_share_the_watch_and_the_metadata_of_an_application(
    registry_address,
    monkeypatch,
    echo_contract,
    echo_impl_type,
    greeter_contract,
    greeter_impl_type,
    consumer,
    provider,
):
    subscribed: list[str] = []
    read: list[str] = []
    subscribe, get = ZookeeperInstanceRegistry.subscribe, MetadataStore.get

    def recording_subscribe(self: ZookeeperInstanceRegistry, app: str) -> typing.Any:
        subscribed.append(app)
        return subscribe(self, app)

    def recording_get(self: MetadataStore, revision: str) -> typing.Any:
        read.append(revision)
        return get(self, revision)

    monkeypatch.setattr(ZookeeperInstanceRegistry, "subscribe", recording_subscribe)
    monkeypatch.setattr(MetadataStore, "get", recording_get)
    app = provider(registry_address, RegistryMode.INSTANCE)
    app.export(greeter_impl_type())
    app.export(echo_impl_type())
    caller = consumer(registry_address, RegistryMode.INSTANCE)
    greeter, echo = caller.refer(greeter_contract), caller.refer(echo_contract)

    async with app, caller:
        assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")
        assert await echo.echo(StringValue(value="b")) == StringValue(value="b")

    assert subscribed == ["greeter-app"]
    assert len(read) == 1


async def test_an_instance_whose_metadata_cannot_be_read_leaves_the_others_callable(
    registry_address, greeter_contract, greeter_impl_type, consumer, provider, zk
):
    good = provider(registry_address, RegistryMode.INSTANCE, name="good-app")
    good.export(greeter_impl_type("good"))
    bad = provider(registry_address, RegistryMode.INSTANCE, name="bad-app")
    bad.export(greeter_impl_type("bad"))
    caller = consumer(registry_address, RegistryMode.INSTANCE)
    greeter = caller.refer(greeter_contract)

    async with good, bad:
        root = "/" + URL.parse(registry_address).parameters["group"]
        async with zk(registry_address) as client:
            [instance_id] = await client.children(f"{root}/bad-app")
            path = f"{root}/bad-app/{instance_id}"
            node = json.loads(await client.get(path) or b"")
            node["payload"]["metadata"]["dubbo.metadata-service.url-params"] = "[]"
            await client.set(path, json.dumps(node).encode())

        async with caller:
            answers = {(await greeter.greet(StringValue(value="b"))).value for _ in range(20)}

    assert answers == {"good: hello b"}


async def test_a_metadata_report_apart_from_the_registry_holds_the_metadata_and_the_mapping(
    registry_address, greeter_contract, greeter_impl_type, provider, registry_config, zk
):
    base, _, query = registry_address.partition("?")
    parameters = dict(parse_qsl(query))
    root = "/" + parameters.pop("group")
    report = MetadataReportConfig(
        address=base + (f"?{urlencode(parameters)}" if parameters else ""), group=f"{root}/report"
    )
    app = provider(registry_address, RegistryMode.INSTANCE, metadata_report=report, metadata_type=MetadataType.REMOTE)
    app.export(greeter_impl_type())
    caller = Dubbo(
        application=ApplicationConfig(name="caller-app"),
        registries={"zk": registry_config(registry_address, mode=RegistryMode.INSTANCE)},
        metadata_report=report,
        env_prefix=None,
    )
    greeter = caller.refer(greeter_contract)

    async with app, caller:
        assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")

        async with zk(registry_address) as client:
            assert len(await client.children(f"{root}/report/metadata/greeter-app")) == 1
            assert await client.get(f"{root}/report/mapping/test.registry.Greeter") is not None
            assert not {"metadata", "mapping"} & set(await client.children(root))


@pytest.mark.parametrize("sync", [True, False])
async def test_optional_local_metadata_copy_follows_its_own_reporting_policy(
    registry_address, greeter_impl_type, provider, zk, monkeypatch, sync
):
    root = "/" + URL.parse(registry_address).parameters["group"]
    center = MetadataReportConfig(address=registry_address, report_metadata=True, sync_report=sync)
    app = provider(registry_address, RegistryMode.INSTANCE, metadata_report=center)
    app.export(greeter_impl_type())
    copying = anyio.Event()
    allowed = anyio.Event()
    original = ZookeeperMetadataReport.publish_app_metadata

    async def copy(report, info):
        copying.set()
        if not sync:
            await allowed.wait()
        await original(report, info)

    monkeypatch.setattr(ZookeeperMetadataReport, "publish_app_metadata", copy)
    async with app, zk(registry_address) as client:
        [instance] = await client.children(root + "/greeter-app")
        metadata = json.loads(await client.get(f"{root}/greeter-app/{instance}"))["payload"]["metadata"]
        assert metadata["dubbo.metadata.storage-type"] == "local"
        revision = metadata["dubbo.metadata.revision"]
        path = f"{root}/metadata/greeter-app/{revision}"
        assert bool(await client.get(path)) is sync
        with anyio.fail_after(5):
            await copying.wait()
            allowed.set()
            while not await client.get(path):
                await anyio.sleep(0.01)
        assert json.loads(await client.get(path))["revision"] == revision


async def test_periodic_reporting_repairs_deleted_records_without_replacing_the_instance(
    registry_address, provider, greeter_impl_type, zk
):
    root = "/" + URL.parse(registry_address).parameters["group"]
    center = MetadataReportConfig(address=registry_address, cycle_report=True, cycle_report_interval=0.1)
    app = provider(registry_address, RegistryMode.INSTANCE, metadata_report=center, metadata_type=MetadataType.REMOTE)
    app.export(greeter_impl_type())
    async with zk(registry_address) as client:
        async with app:
            [instance] = await client.children(root + "/greeter-app")
            node = await client.get(f"{root}/greeter-app/{instance}")
            revision = json.loads(node)["payload"]["metadata"]["dubbo.metadata.revision"]
            path = f"{root}/metadata/greeter-app/{revision}"
            mapping = root + "/mapping/test.registry.Greeter"
            await client.delete(path)
            await client.delete(mapping)
            with anyio.fail_after(5):
                while not (await client.get(path) and await client.get(mapping)):
                    await anyio.sleep(0.01)
            assert await client.get(f"{root}/greeter-app/{instance}") == node
        await client.delete(path)
        await anyio.sleep(0.2)
        assert await client.get(path) is None


async def test_consumers_follow_the_applications_mapped_to_an_interface(
    registry_address, consumer_updates, greeter_contract, greeter_impl_type, consumer, provider
):
    first = provider(registry_address, RegistryMode.INSTANCE, name="first-app")
    first.export(greeter_impl_type("first"))
    second = provider(registry_address, RegistryMode.INSTANCE, name="second-app")
    second.export(greeter_impl_type("second"))
    caller = consumer(registry_address, RegistryMode.INSTANCE, routers=_UPDATES, loadbalance="roundrobin")
    greeter = caller.refer(greeter_contract)

    async with first, caller:
        assert await greeter.greet(StringValue(value="b")) == StringValue(value="first: hello b")
        since = len(consumer_updates.snapshots)
        async with second:
            await consumer_updates.wait_for(lambda urls: len(urls) == 2, since=since)
            # Calls go to the first application while the connection to the second is still being made.
            answers = set()
            with anyio.fail_after(5):
                while len(answers) < 2:
                    answers.add((await greeter.greet(StringValue(value="b"))).value)
            assert answers == {"first: hello b", "second: hello b"}


@pytest.mark.parametrize(
    "registry",
    [pytest.param("zookeeper", marks=pytest.mark.zookeeper), pytest.param("nacos", marks=pytest.mark.nacos)],
)
async def test_one_reference_follows_a_rolling_application_through_an_empty_registry(
    request, registry, consumer_updates, greeter_contract, greeter_impl_type, consumer, provider, zk, delete_tree
):
    server = request.getfixturevalue(registry)
    root = f"roll-{uuid.uuid4().hex}"
    if registry == "zookeeper":
        address = f"zookeeper://{root}:{uuid.uuid4().hex}@{server}?group={root}&rootPath=/{root}/instances"
    else:
        address = f"nacos://{server}?namespace={root}&group={root}&nacos.group=instances-{root}"

    def replica(name, storage):
        app = provider(address, RegistryMode.INSTANCE, name=root, metadata_type=storage)
        app.export(greeter_impl_type(name))
        return app

    caller = consumer(address, RegistryMode.INSTANCE, routers=_UPDATES, protocol="tri", check=False, retries=0)
    greeter = caller.refer(greeter_contract)
    first = replica("old", MetadataType.LOCAL)
    second = replica("new", MetadataType.REMOTE)
    restarted = replica("back", MetadataType.LOCAL)
    revision = None

    async def wait_for(*apps):
        ports = sorted(app.exported_urls[0].port for app in apps)
        await consumer_updates.wait_for(lambda urls: sorted(url.port for url in urls) == ports, since=since)

    try:
        async with caller:
            since = len(consumer_updates.snapshots)
            async with first:
                await wait_for(first)
                assert await greeter.greet(StringValue(value="b")) == StringValue(value="old: hello b")
                since = len(consumer_updates.snapshots)
                async with second:
                    await wait_for(first, second)
                    if registry == "nacos":
                        from dubbo.transport.nacos import get_nacos_naming_client

                        async with ApplicationScope() as scope:
                            url = URL.parse(address).replace(attributes={APPLICATION_SCOPE: scope})
                            naming = await get_nacos_naming_client(url)
                            async with naming.watch(root, f"instances-{root}") as snapshots:
                                with anyio.fail_after(10):
                                    async for instances in snapshots:
                                        remote = [i for i in instances if i.port == second.exported_urls[0].port]
                                        if remote:
                                            revision = remote[0].metadata["dubbo.metadata.revision"]
                                            break
                    since = len(consumer_updates.snapshots)
                await wait_for(first)
                since = len(consumer_updates.snapshots)
            await wait_for()
            with pytest.raises(RpcError) as unavailable:
                await greeter.greet(StringValue(value="b"))
            assert unavailable.value.status == Status.UNAVAILABLE

            since = len(consumer_updates.snapshots)
            async with restarted:
                await wait_for(restarted)
                assert await greeter.greet(StringValue(value="b")) == StringValue(value="back: hello b")
    finally:
        if registry == "zookeeper":
            async with zk(address) as client:
                await delete_tree(client, f"/{root}")
        else:
            from v2.nacos import ConfigParam

            from dubbo.transport.nacos import get_nacos_config_client

            async with ApplicationScope() as scope:
                config = await get_nacos_config_client(
                    URL.parse(address).replace(attributes={APPLICATION_SCOPE: scope})
                )
                await config._connected().remove_config(ConfigParam(data_id="test.registry.Greeter", group="mapping"))
                if revision is not None:
                    await config._connected().remove_config(ConfigParam(data_id=root, group=revision))


async def test_provided_by_skips_the_mapping(
    registry_address, greeter_contract, greeter_impl_type, consumer, provider, zk
):
    app = provider(registry_address, RegistryMode.INSTANCE)
    app.export(greeter_impl_type())
    caller = consumer(registry_address, RegistryMode.INSTANCE, provided_by=("greeter-app",))
    greeter = caller.refer(greeter_contract)

    async with app:
        root = "/" + URL.parse(registry_address).parameters["group"]
        async with zk(registry_address) as client:
            await client.delete(f"{root}/mapping/test.registry.Greeter")

        async with caller:
            assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")


async def test_a_reference_without_providers_fails_its_calls_as_unavailable(
    registry_address, greeter_contract, consumer
):
    caller = consumer(registry_address, RegistryMode.ALL, check=False)
    greeter = caller.refer(greeter_contract)

    async with caller:
        with pytest.raises(RpcError, match="UNAVAILABLE") as raised:
            await greeter.greet(StringValue(value="b"))

    assert raised.value.status is Status.UNAVAILABLE


async def test_startup_fails_when_a_reference_that_checks_has_no_provider(
    registry_address, monkeypatch, greeter_contract, consumer
):
    monkeypatch.setattr("dubbo.application._CHECK_GRACE", 0.1)
    caller = consumer(registry_address, RegistryMode.INTERFACE)
    caller.refer(greeter_contract)

    with pytest.raises(RpcError, match="UNAVAILABLE") as raised:
        async with caller:
            pass

    assert raised.value.status is Status.UNAVAILABLE
    assert "test.registry.Greeter" in str(raised.value)


@pytest.mark.parametrize("mode", list(RegistryMode))
async def test_startup_fails_on_a_registry_scheme_without_an_implementation(
    mode, greeter_contract, greeter_impl_type, consumer, provider
):
    caller = consumer("etcd://127.0.0.1:2379", mode)
    caller.refer(greeter_contract)
    app = provider("etcd://127.0.0.1:2379", mode)
    app.export(greeter_impl_type())

    for application in (caller, app):
        with pytest.raises(ExtensionError, match="unknown extension 'etcd'"):
            async with application:
                pass


async def test_a_reference_finds_the_provider_its_own_application_registers(
    registry_address, greeter_contract, greeter_impl_type, provider
):
    app = provider(registry_address, RegistryMode.INTERFACE)
    app.export(greeter_impl_type())
    greeter = app.refer(greeter_contract)

    async with app:
        assert await greeter.greet(StringValue(value="b")) == StringValue(value="a: hello b")


async def test_an_all_consumer_calls_the_providers_found_by_instance_while_there_are_any(
    registry_address, greeter_contract, greeter_impl_type, consumer, provider
):
    by_instance = provider(registry_address, RegistryMode.INSTANCE, name="instance-app")
    by_instance.export(greeter_impl_type("instance"))
    by_interface = provider(registry_address, RegistryMode.INTERFACE, name="interface-app")
    by_interface.export(greeter_impl_type("interface"))
    caller = consumer(registry_address, RegistryMode.ALL)
    greeter = caller.refer(greeter_contract)

    async with by_instance, by_interface, caller:
        answers = {(await greeter.greet(StringValue(value="b"))).value for _ in range(20)}

    assert answers == {"instance: hello b"}


async def test_a_reference_of_several_registries_calls_the_preferred_one(
    registry_address, greeter_contract, greeter_impl_type, provider, registry_config
):
    root = URL.parse(registry_address).parameters["group"]
    other_address = registry_address.replace(f"group={root}", f"group={root}/other")

    def serving(address: str, name: str) -> Dubbo:
        app = provider(address, RegistryMode.INTERFACE, name=name)
        app.export(greeter_impl_type(name))
        return app

    caller = Dubbo(
        application=ApplicationConfig(name="caller-app"),
        registries={
            "one": registry_config(registry_address, mode=RegistryMode.INTERFACE),
            "two": registry_config(other_address, mode=RegistryMode.INTERFACE, preferred=True),
        },
        env_prefix=None,
    )
    greeter = caller.refer(greeter_contract)

    async with serving(registry_address, "one"), serving(other_address, "two"), caller:
        # The providers of the preferred registry take the calls once they are connected.
        with anyio.fail_after(5):
            while (await greeter.greet(StringValue(value="b"))).value != "two: hello b":
                await anyio.sleep(0.01)
        answers = {(await greeter.greet(StringValue(value="b"))).value for _ in range(20)}

    assert answers == {"two: hello b"}


async def _until(values, predicate):
    with anyio.fail_after(5):
        async for value in values:
            if predicate(value):
                return value
    pytest.fail("the watch ended before the expected change")


@asynccontextmanager
async def _registered_weights(client, root, mode):
    if mode is RegistryMode.INTERFACE:
        async with client.watch_children(f"{root}/test.registry.Greeter/providers") as snapshots:

            async def weights():
                async for nodes in snapshots:
                    if len(nodes) == 1:
                        yield _parse_full_string(unquote_plus(nodes[0])).parameters.get("weight")

            yield weights()
    else:
        [instance] = await client.children(f"{root}/greeter-app")
        async with client.watch(f"{root}/greeter-app/{instance}") as snapshots:

            async def weights():
                async for data in snapshots:
                    if data:
                        revision = json.loads(data)["payload"]["metadata"]["dubbo.metadata.revision"]
                        metadata = json.loads(await client.get(f"{root}/metadata/greeter-app/{revision}"))
                        [service] = metadata["services"].values()
                        yield service["params"].get("weight")

            yield weights()


async def test_an_instance_publishes_the_advertised_port_of_its_protocol_over_that_of_the_application(
    registry_address, registry_config, greeter_impl_type, instance_metadata
):
    app = Dubbo(
        application=ApplicationConfig(name="greeter-app", metadata_type=MetadataType.LOCAL, advertised_port=40000),
        registries={"zk": registry_config(registry_address, mode=RegistryMode.INSTANCE)},
        protocols={"tri": ProtocolConfig(name="tri", host="127.0.0.1", port=0, advertised_port=30051)},
        shutdown=ShutdownConfig(unregister_wait=0),
        env_prefix=None,
    )
    app.export(greeter_impl_type())

    async with app:
        metadata = await instance_metadata(registry_address, "greeter-app")

    assert json.loads(metadata["dubbo.endpoints"]) == [{"port": 30051, "protocol": "tri"}]
    assert json.loads(metadata["dubbo.metadata-service.url-params"])["port"] == "30051"


@pytest.mark.parametrize("protocol", ["tri", "dubbo"])
async def test_shared_tcp_connection_limit_counts_both_protocols_and_releases_on_disconnect(protocol):
    settings = ProtocolConfig(host="127.0.0.1", port=0, ext_protocol="dubbo", accepts=1)
    app = Dubbo(protocols={"tri": settings}, env_prefix=None)
    app.export(_HelloImpl())
    async with app:
        urls = {url.protocol: str(url) for url in app.exported_urls}
        first = Dubbo(env_prefix=None)
        second = Dubbo(consumer=ConsumerConfig(check_reference_timeout=0.15), env_prefix=None)
        left = first.refer(_Hello, url=urls[protocol])
        right = second.refer(_Hello, url=urls["dubbo" if protocol == "tri" else "tri"])
        async with first:
            assert await left.hello("one") == "hello one"
            async with await anyio.connect_tcp("127.0.0.1", app.exported_urls[0].port) as refused:
                with pytest.raises(anyio.EndOfStream):
                    await refused.receive()
            assert await left.hello("again") == "hello again"
        async with second:
            assert await right.hello("two") == "hello two"


@pytest.mark.parametrize("protocol", ["tri", "dubbo"])
async def test_private_connections_and_shared_connections_rotate_over_real_peer_ports(protocol):
    class Peer(_Hello):
        async def hello(self, name: str) -> str:
            return dubbo.incoming().peer or ""

    app = Dubbo(
        protocols={protocol: ProtocolConfig(host="127.0.0.1", port=0, serialization="hessian2")}, env_prefix=None
    )
    app.export(Peer())
    async with app:
        [url] = app.exported_urls
        caller = Dubbo(consumer=ConsumerConfig(share_connections=2), env_prefix=None)
        a = caller.refer(_Hello, name="shared-a", url=str(url))
        b = caller.refer(_Hello, name="shared-b", url=str(url))
        c = caller.refer(_Hello, name="private", url=str(url), config=ReferenceConfig(connections=2))
        async with caller:
            ports = [await a.hello("") for _ in range(4)]
            assert ports[:2] == ports[2:]
            assert len(set(ports)) == 2
            assert [await b.hello("") for _ in range(2)] == ports[:2]
            other = {await c.hello("") for _ in range(4)}
            assert len(other) == 2
            assert other.isdisjoint(ports)


@pytest.mark.parametrize("sync", [False, True])
async def test_provider_definitions_include_both_names_and_never_the_token(registry_address, provider, zk, sync):
    root = "/" + URL.parse(registry_address).parameters["group"]
    report = MetadataReportConfig(address=registry_address, report_definition=True, sync_report=sync)
    app = provider(registry_address + "&simplified=true", RegistryMode.ALL, metadata_report=report)
    app.export(_ProtoHelloImpl(), config=ServiceConfig(token="private-value"))
    async with app, zk(registry_address) as client:
        for name in ("api.Hello", "com.acme.Hello"):
            node = f"{root}/metadata/{name}/provider/greeter-app"
            with anyio.fail_after(5):
                while not (data := await client.get(node)):
                    assert not sync
                    await anyio.sleep(0.01)
            assert b"private-value" not in data
            definition = json.loads(data)
            assert definition["canonicalName"] == name
            assert definition["methods"] == [
                {
                    "name": "hello",
                    "parameterTypes": ["com.google.protobuf.StringValue"],
                    "returnType": "com.google.protobuf.StringValue",
                }
            ]


async def test_java_interface_definition_uses_the_service_version_then_group(registry_address, provider, zk):
    root = "/" + URL.parse(registry_address).parameters["group"]
    report = MetadataReportConfig(address=registry_address, report_definition=True, sync_report=True)
    app = provider(registry_address, RegistryMode.INTERFACE, metadata_report=report)
    app.export(_HelloImpl(), config=ServiceConfig(version="1.2", group="blue", serialization="hessian2"))
    async with app, zk(registry_address) as client:
        data = await client.get(f"{root}/metadata/test.registry.Hello/1.2/blue/provider/greeter-app")
        assert json.loads(data)["methods"] == [
            {"name": "hello", "parameterTypes": ["java.lang.String"], "returnType": "java.lang.String"}
        ]


@pytest.mark.parametrize("mode", [RegistryMode.INTERFACE, RegistryMode.INSTANCE])
@pytest.mark.parametrize("protocol", ["tri", "dubbo"])
async def test_java_serialization_preferences_publish_only_the_usable_encoding(
    registry_address, registry_config, consumer, mode, protocol
):
    registry = registry_config(registry_address, mode=mode)
    app = Dubbo(
        application=ApplicationConfig(name="formats"),
        protocols={protocol: ProtocolConfig(host="127.0.0.1", port=0, prefer_serialization=("fastjson2", "hessian2"))},
        registries={"zk": registry},
        shutdown=ShutdownConfig(unregister_wait=0),
        env_prefix=None,
    )
    app.export(_HelloImpl())
    caller = consumer(registry_address, mode)
    hello = caller.refer(_Hello)
    async with app, caller:
        [url] = [url for url in app.exported_urls if url.path == "test.registry.Hello"]
        assert url.parameters["prefer.serialization"] == url.parameters["serialization"] == "hessian2"
        assert await hello.hello("encoded") == "hello encoded"


@pytest.mark.parametrize("protocol", ["tri", "dubbo"])
async def test_no_common_object_serialization_fails_before_connecting(protocol):
    caller = Dubbo(env_prefix=None)
    caller.refer(_Hello, url=f"{protocol}://127.0.0.1:1?prefer.serialization=unknown")
    with pytest.raises(ConfigError, match="no common Java serialization"):
        await caller.__aenter__()


async def test_java_serialization_preferences_do_not_turn_a_protobuf_route_into_a_wrapper():
    app = Dubbo(protocols={"tri": ProtocolConfig(host="127.0.0.1", port=0)}, env_prefix=None)
    app.export(_ProtoHelloImpl(), config=ServiceConfig(prefer_serialization=("hessian2",)))
    async with app:
        [url] = app.exported_urls
        assert "prefer.serialization" not in url.parameters
        caller = Dubbo(env_prefix=None)
        hello = caller.refer(
            _ProtoHello,
            url=str(url.update_parameters({"prefer.serialization": "fastjson2,hessian2", "serialization": "hessian2"})),
        )
        async with caller:
            assert await hello.hello(StringValue(value="pb")) == StringValue(value="pb")


@pytest.mark.parametrize("protocol", ["tri", "dubbo"])
async def test_an_application_can_serve_both_cleartext_and_mutual_tls_with_encrypted_keys(protocol):
    certificates = Path(__file__).resolve().parents[2] / "certificates"
    cert = certificates / "localhost-cert.pem"
    encrypted = certificates / "localhost-key-encrypted.pem"
    tls = TLSConfig(
        server_certfile=cert,
        server_keyfile=encrypted,
        server_key_password="dubbo",
        server_cafile=cert,
        client_certfile=cert,
        client_keyfile=encrypted,
        client_key_password="dubbo",
        client_cafile=cert,
        server_hostname="localhost",
    )
    secure, clear = _free_ports(2)
    protocols = {
        "secure": ProtocolConfig(name=protocol, host="127.0.0.1", port=secure, serialization="hessian2"),
        "clear": ProtocolConfig(
            name=protocol, host="127.0.0.1", port=clear, serialization="hessian2", ssl_enabled=False
        ),
    }
    app = Dubbo(protocols=protocols, tls=tls, env_prefix=None)
    app.export(_HelloImpl())
    secure_ref = app.refer(
        _Hello, name="secure", url=f"{protocol}://127.0.0.1:{secure}", config=ReferenceConfig(serialization="hessian2")
    )
    clear_ref = app.refer(
        _Hello,
        name="clear",
        url=f"{protocol}://127.0.0.1:{clear}",
        config=ReferenceConfig(serialization="hessian2", ssl_enabled=False),
    )
    async with app:
        assert await secure_ref.hello("secure") == "hello secure"
        assert await clear_ref.hello("clear") == "hello clear"
        assert "tls-key-file" not in app.exported_urls[1].parameters


@pytest.mark.parametrize(("primary", "extra"), [("tri", "dubbo"), ("dubbo", "tri")])
async def test_shared_ports_do_not_add_an_unrequested_fallback_to_serialization_preferences(primary, extra):
    settings = ProtocolConfig(host="127.0.0.1", port=0, ext_protocol=extra, prefer_serialization=("unknown",))
    app = Dubbo(protocols={primary: settings}, env_prefix=None)
    app.export(_HelloImpl())
    with pytest.raises(ConfigError, match="no common Java serialization"):
        await app.__aenter__()


async def test_service_payload_isolated_by_group_on_one_dubbo_listener():
    seen = []

    class Greeter(_Hello):
        async def hello(self, name: str) -> str:
            seen.append(name)
            return "x" * 2048 if name == "long" else name

    app = Dubbo(protocols={"dubbo": ProtocolConfig(host="127.0.0.1", port=0, payload=4096)}, env_prefix=None)
    app.export(Greeter(), name="small", config=ServiceConfig(group="small", payload=512))
    app.export(Greeter(), name="large", config=ServiceConfig(group="large", payload=3072))
    async with app:
        urls = {url.parameters["group"]: url for url in app.exported_urls}
        assert urls["small"].port == urls["large"].port
        caller = Dubbo(consumer=ConsumerConfig(retries=0), env_prefix=None)
        small = caller.refer(_Hello, name="small", url=str(urls["small"]))
        large = caller.refer(_Hello, name="large", url=str(urls["large"]))
        async with caller:
            with pytest.raises(RpcError, match="payload"):
                await small.hello("x" * 1024)
            assert seen == []
            with pytest.raises(RpcError, match="payload"):
                await small.hello("long")
            assert seen == ["long"]
            assert await large.hello("x" * 1024) == "x" * 1024
            assert await large.hello("long") == "x" * 2048
            assert await small.hello("ok") == "ok"


@dubbo.service("test.registry.Catalog")
class _Catalog(typing.Protocol):
    async def search(self, item: str) -> list[str]: ...


class _CatalogImpl(_Catalog):
    def __init__(self, group):
        self.group = group

    async def search(self, item: str) -> list[str]:
        return [f"{self.group} {item}"]


@pytest.mark.parametrize("mode", [RegistryMode.INTERFACE, RegistryMode.INSTANCE])
async def test_mergeable_cluster_calls_groups_sharing_a_provider_address(
    registry_address, registry_config, consumer, mode
):
    app = Dubbo(
        application=ApplicationConfig(name="grouped-catalog"),
        registries={"zk": registry_config(registry_address, mode=mode)},
        protocols={"tri": ProtocolConfig(host="127.0.0.1", port=0, serialization="hessian2")},
        shutdown=ShutdownConfig(unregister_wait=0),
        env_prefix=None,
    )
    for group in ("a", "b", "c"):
        app.export(_CatalogImpl(group), name=group, config=ServiceConfig(group=group))
    async with app:
        caller = consumer(registry_address, mode)
        catalog = caller.refer(
            _Catalog,
            config=ReferenceConfig(group="a,b", cluster="mergeable", methods={"search": MethodConfig(merger="true")}),
        )
        async with caller:
            assert sorted(await catalog.search("book")) == ["a book", "b book"]


@pytest.mark.parametrize("protocol", ["tri", "dubbo"])
async def test_workload_certificate_provider_spans_the_application_lifetime(protocol, isolated_extensions, tmp_path):
    events = []
    certificates = Path(__file__).resolve().parents[2] / "certificates"
    cert = certificates / "localhost-cert.pem"
    key = certificates / "localhost-key.pem"
    token = tmp_path / "workload.jwt"
    token.write_text("test-only")

    class Workload:
        @asynccontextmanager
        async def open(self, config):
            assert (config.ca_address, config.env_type) == ("ca.test:8443", "test")
            assert Path(config.oidc_token_path).read_text() == "test-only"
            events.append("issued")
            try:
                yield TLSConfig(certfile=cert, keyfile=key, cafile=config.ca_cert_path, server_hostname="localhost")
            finally:
                events.append("released")

    extensions.register(CertificateProvider, "workload", Workload)
    tls = TLSConfig(
        cert_provider="workload",
        ca_address="ca.test:8443",
        env_type="test",
        oidc_token_path=token,
        ca_cert_path=cert,
    )
    [port] = _free_ports(1)
    app = Dubbo(
        protocols={protocol: ProtocolConfig(host="127.0.0.1", port=port, serialization="hessian2")},
        tls=tls,
        env_prefix=None,
    )
    app.export(_HelloImpl())
    hello = app.refer(_Hello, url=f"{protocol}://127.0.0.1:{port}", config=ReferenceConfig(serialization="hessian2"))
    async with app:
        assert await hello.hello("secure") == "hello secure"
        assert events == ["issued"]
        [url] = app.exported_urls
        assert url.parameters["ssl-enabled"] == "true"
        for text in (str(url), repr(tls)):
            assert "ca.test" not in text
            assert "workload.jwt" not in text
    assert events == ["issued", "released"]


async def test_workload_certificate_provider_errors_never_downgrade_to_plaintext(isolated_extensions):
    events = []

    class Empty:
        @asynccontextmanager
        async def open(self, config):
            try:
                yield TLSConfig()
            finally:
                events.append("released")

    with pytest.raises(ValueError, match="require a cert_provider"):
        TLSConfig(ca_address="ca.test:8443")
    extensions.register(CertificateProvider, "empty", Empty)
    for name in ("missing", "empty"):
        app = Dubbo(tls=TLSConfig(cert_provider=name), env_prefix=None)
        app.export(_HelloImpl())
        with pytest.raises(ConfigError, match="certificate provider"):
            await app.__aenter__()
        assert not app.running
    assert events == ["released"]


@pytest.mark.parametrize("mode", [RegistryMode.INTERFACE, RegistryMode.INSTANCE, RegistryMode.ALL])
async def test_a_media_restriction_tracks_provider_addition_and_withdrawal(
    registry_address, consumer_updates, greeter_contract, greeter_impl_type, consumer, provider, mode
):
    old = provider(registry_address, mode, name="old-app")
    old.export(greeter_impl_type("old"))
    new = provider(registry_address, mode, name="new-app")
    new.export(
        greeter_impl_type("new"), config=ServiceConfig(content_types=("application/json", "application/grpc+proto"))
    )
    app = consumer(registry_address, mode, routers=_UPDATES, loadbalance="roundrobin")
    greeter = app.refer(greeter_contract)
    request = StringValue(value="x")
    async with old, app:
        assert (await greeter.greet(request)).value == "old: hello x"
        with dubbo.outgoing(content_type="application/json"):
            with pytest.raises(RpcError, match="no compatible") as caught:
                await greeter.greet(request)
            assert caught.value.status == Status.FAILED_PRECONDITION
            since = len(consumer_updates.snapshots)
            async with new:
                await consumer_updates.wait_for(lambda urls: len(urls) == 2, since=since)
                for _ in range(4):
                    assert (await greeter.greet(request)).value == "new: hello x"
                since = len(consumer_updates.snapshots)
            await consumer_updates.wait_for(lambda urls: len(urls) == 1, since=since)
            with pytest.raises(RpcError, match="no compatible"):
                await greeter.greet(request)
        assert (await greeter.greet(request)).value == "old: hello x"
