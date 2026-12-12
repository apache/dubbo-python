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

import asyncio
from types import SimpleNamespace

import anyio
import pytest
from v2.nacos import Instance, NacosException

from dubbo.transport.nacos import NacosError, NacosInstance
from dubbo.transport.nacos.sdk import naming
from dubbo.transport.nacos.sdk.naming import SdkNacosNamingClient
from dubbo.url import URL


class _Connecting:
    """A naming service of the SDK that connects at once, for a fake to subclass with the calls it serves."""

    def __init__(self):
        self.grpc_client_proxy = self
        self.rpc_client = self

    async def start(self):
        self.redo_service = SimpleNamespace(_listen_task=asyncio.create_task(anyio.sleep_forever()))

    async def server_health(self):
        return True

    async def register_connection_listener(self, listener):
        pass

    async def shutdown(self):
        pass


@pytest.mark.anyio
async def test_sdk_watch_leaves_out_unhealthy_or_disabled_instances(monkeypatch):
    class Naming(_Connecting):
        def __init__(self):
            super().__init__()
            self.unsubscribed = []

        async def subscribe(self, param):
            pass

        async def unsubscribe(self, param):
            self.unsubscribed.append((param.service_name, param.group_name))

        async def list_instances(self, param):
            return [
                Instance(ip="h", port=1, metadata={"a": "b"}),
                Instance(ip="h", port=2, healthy=False),
                Instance(ip="h", port=3, enabled=False),
            ]

    service = Naming()
    monkeypatch.setattr(naming, "NacosNamingService", lambda settings: service)

    async with SdkNacosNamingClient(URL.parse("nacos://n")) as client, client.watch("service", "group") as snapshots:
        with anyio.fail_after(5):
            assert await anext(snapshots) == [NacosInstance(host="h", port=1, metadata={"a": "b"})]

    assert service.unsubscribed == [("service", "group")]


class _Registering(_Connecting):
    """A naming service that records what it holds of each service, by host and port, and fails when told."""

    def __init__(self):
        super().__init__()
        self.held = {}
        self.failures = []
        # Whether a registration the server has taken waits, as the SDK does for its redo state.
        self.hanging = False
        # An event a registration the server has taken waits for, if any.
        self.gate = None

    async def register_instance(self, param):
        if not param.ephemeral:
            self.held[param.ip, param.port] = dict(param.metadata)
            return True
        return await self.batch_register_instances(SimpleNamespace(instances=[param]))

    async def batch_register_instances(self, param):
        if self.failures:
            raise self.failures.pop()
        self.held = {(instance.ip, instance.port): dict(instance.metadata) for instance in param.instances}
        if self.hanging:
            await anyio.sleep_forever()
        if self.gate is not None:
            await self.gate.wait()
        return True

    async def deregister_instance(self, param):
        self.held.pop((param.ip, param.port), None)
        return True


@pytest.fixture
def registering(monkeypatch):
    service = _Registering()
    monkeypatch.setattr(naming, "NacosNamingService", lambda settings: service)
    return service


@pytest.mark.anyio
async def test_persistent_instances_are_registered_and_removed_individually(registering):
    first = NacosInstance(host="h", port=1, ephemeral=False)
    second = NacosInstance(host="h", port=2, ephemeral=False)
    async with (
        SdkNacosNamingClient(URL.parse("nacos://n")) as client,
        client.keep_registered("service", "group", first),
    ):
        async with client.keep_registered("service", "group", second):
            assert registering.held == {("h", 1): {}, ("h", 2): {}}
        assert registering.held == {("h", 1): {}}
    assert registering.held == {}


@pytest.mark.anyio
async def test_sdk_leaves_an_instance_kept_again_at_its_address_as_the_earlier_keeper_exits(registering):
    old = NacosInstance(host="h", port=1, metadata={"weight": "100"})
    new = NacosInstance(host="h", port=1, metadata={"weight": "50"})

    async with SdkNacosNamingClient(URL.parse("nacos://n")) as client:
        earlier = client.keep_registered("service", "group", old)
        await earlier.__aenter__()
        async with client.keep_registered("service", "group", new):
            await earlier.__aexit__(None, None, None)
            held = dict(registering.held)

    assert (held, registering.held) == ({("h", 1): {"weight": "50"}}, {})


@pytest.mark.anyio
async def test_sdk_keeper_that_exits_while_another_registers_its_address_leaves_the_new_one(registering):
    old = NacosInstance(host="h", port=1, metadata={"weight": "100"})
    new = NacosInstance(host="h", port=1, metadata={"weight": "50"})

    async with SdkNacosNamingClient(URL.parse("nacos://n")) as client, anyio.create_task_group() as tasks:
        earlier = client.keep_registered("service", "group", old)
        await earlier.__aenter__()
        registering.gate = anyio.Event()
        later = client.keep_registered("service", "group", new)
        tasks.start_soon(later.__aenter__)
        await anyio.wait_all_tasks_blocked()
        # The earlier keeper exits while the later one holds the registration lock.
        tasks.start_soon(earlier.__aexit__, None, None, None)
        await anyio.wait_all_tasks_blocked()
        registering.gate.set()
        await anyio.wait_all_tasks_blocked()
        held = dict(registering.held)
        await later.__aexit__(None, None, None)

    assert held == {("h", 1): {"weight": "50"}}


@pytest.mark.anyio
async def test_sdk_that_fails_to_keep_an_instance_holds_again_what_it_held_before(registering):
    kept = NacosInstance(host="h", port=1, metadata={"weight": "100"})
    other = NacosInstance(host="h", port=2)

    async with SdkNacosNamingClient(URL.parse("nacos://n")) as client, client.keep_registered("s", "g", kept):
        registering.failures.append(ConnectionError("the connection was lost after the request went out"))
        registering.held[("h", 2)] = {}
        with pytest.raises(ConnectionError):
            async with client.keep_registered("s", "g", other):
                pytest.fail("the instance was not registered")

        assert registering.held == {("h", 1): {"weight": "100"}}


@pytest.mark.anyio
async def test_sdk_that_fails_to_deregister_an_instance_leaves_it_out_of_the_next_registration(registering):
    a, b, c = (NacosInstance(host="h", port=port) for port in (1, 2, 3))

    async with SdkNacosNamingClient(URL.parse("nacos://n")) as client:
        first = client.keep_registered("s", "g", a)
        await first.__aenter__()
        async with client.keep_registered("s", "g", b):
            registering.failures.append(ConnectionError("the server is away"))
            with pytest.raises(ConnectionError):
                await first.__aexit__(None, None, None)
            async with client.keep_registered("s", "g", c):
                held = set(registering.held)

    assert held == {("h", 2), ("h", 3)}


@pytest.mark.anyio
async def test_sdk_keeper_that_exits_after_the_client_closed_does_nothing(registering):
    client = SdkNacosNamingClient(URL.parse("nacos://n"))
    async with client:
        keeper = client.keep_registered("s", "g", NacosInstance(host="h", port=1))
        await keeper.__aenter__()

    await keeper.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_sdk_cancelled_while_keeping_an_instance_holds_again_what_it_held_before(registering):
    async with SdkNacosNamingClient(URL.parse("nacos://n")) as client:
        registering.hanging = True
        with anyio.move_on_after(0.1):
            async with client.keep_registered("s", "g", NacosInstance(host="h", port=1)):
                pytest.fail("the instance was not registered")

        assert registering.held == {}


@pytest.mark.anyio
async def test_sdk_watch_cancelled_while_subscribing_leaves_no_callback(monkeypatch):
    class Naming(_Connecting):
        def __init__(self):
            super().__init__()
            self.callbacks = []

        async def subscribe(self, param):
            # The SDK holds the callback before the server answers.
            self.callbacks.append(param.subscribe_callback)
            await anyio.sleep_forever()

        async def unsubscribe(self, param):
            self.callbacks.remove(param.subscribe_callback)

    service = Naming()
    monkeypatch.setattr(naming, "NacosNamingService", lambda settings: service)

    async with SdkNacosNamingClient(URL.parse("nacos://n")) as client:
        with anyio.move_on_after(0.1):
            async with client.watch("service", "group"):
                pytest.fail("the watch was not cancelled")

        assert service.callbacks == []


class _Server(_Registering):
    """A naming service that holds what it is told, as the SDK's, each call taking event loop steps."""

    def __init__(self):
        super().__init__()
        # The redo service of the SDK starts its task as it is made, before the connection.
        self.redo_service = SimpleNamespace(_listen_task=asyncio.create_task(anyio.sleep_forever()))
        self.started = False
        self.shut_down = False
        self.callbacks = []
        self.refuse = False
        self.failure = None

    async def start(self):
        await anyio.sleep(0)
        self.started = True

    async def shutdown(self):
        await anyio.sleep(0)
        self.shut_down = True

    async def batch_register_instances(self, param):
        await anyio.sleep(0)
        if self.failure is not None:
            raise self.failure
        registered = await super().batch_register_instances(param)
        await anyio.sleep(0)
        return registered and not self.refuse

    async def deregister_instance(self, param):
        await anyio.sleep(0)
        return await super().deregister_instance(param)

    async def subscribe(self, param):
        # The SDK holds the callback before the server answers.
        self.callbacks.append(param.subscribe_callback)
        await anyio.sleep(0)
        if self.failure is not None:
            raise self.failure

    async def unsubscribe(self, param):
        # The SDK drops the callback before it tells the server.
        self.callbacks.remove(param.subscribe_callback)
        await anyio.sleep(0)

    async def list_instances(self, param):
        await anyio.sleep(0)
        return [Instance(ip=ip, port=port, metadata=dict(metadata)) for (ip, port), metadata in self.held.items()]


@pytest.fixture
def server(monkeypatch):
    services = []

    def create(settings):
        services.append(_Server())
        return services[-1]

    monkeypatch.setattr(naming, "NacosNamingService", create)
    return services


@pytest.mark.anyio
async def test_sdk_leaves_what_is_registered_whenever_a_keeper_is_cancelled(cancel_at_every_step, server):
    base = NacosInstance(host="h", port=0)
    # What a keeper cancelled while it exits may leave to the connection.
    possible_leftovers: set[tuple[str, int]] = set()
    ports = iter(range(1, 1000))

    async with SdkNacosNamingClient(URL.parse("nacos://n")) as client, client.keep_registered("s", "g", base):
        [service] = server

        async def run():
            instance = NacosInstance(host="h", port=next(ports))
            address = (instance.host, instance.port)
            entered = False
            try:
                async with client.keep_registered("s", "g", instance):
                    entered = True
                    await anyio.sleep(0)
            finally:
                if entered:
                    possible_leftovers.add(address)
                run.entered, run.address = entered, address

        async def check(completed):
            held = set(service.held)
            # Entering is all or nothing; an exit that finishes removes the instance.
            assert held - possible_leftovers == {("h", 0)}
            if completed or not run.entered:
                assert run.address not in held

        await cancel_at_every_step(run, check, sockets=False)


@pytest.mark.anyio
async def test_sdk_leaves_no_callback_whenever_a_watch_is_cancelled(cancel_at_every_step, server):
    async with SdkNacosNamingClient(URL.parse("nacos://n")) as client:
        [service] = server

        async def run():
            async with client.watch("s", "g") as snapshots:
                assert await anext(snapshots) == []

        async def check(completed):
            assert service.callbacks == []

        await cancel_at_every_step(run, check, sockets=False)


@pytest.mark.anyio
async def test_sdk_shuts_down_the_service_of_a_connection_that_is_cancelled_while_it_starts(
    cancel_at_every_step, server
):
    async def run():
        client = SdkNacosNamingClient(URL.parse("nacos://n"))
        await client.__aenter__()
        with anyio.CancelScope(shield=True):
            await client.aclose()

    async def check(completed):
        assert [service.shut_down for service in server] == [True] * len(server)
        server.clear()

    await cancel_at_every_step(run, check, sockets=False)


@pytest.mark.anyio
async def test_sdk_that_is_closed_twice_disconnects_once(server):
    client = await SdkNacosNamingClient(URL.parse("nacos://n")).__aenter__()

    await client.aclose()
    await client.aclose()

    assert [service.shut_down for service in server] == [True]


@pytest.mark.anyio
async def test_sdk_that_is_not_connected_refuses_to_watch_or_keep(server):
    client = SdkNacosNamingClient(URL.parse("nacos://n"))

    with pytest.raises(RuntimeError, match="the Nacos naming client is not connected"):
        async with client.watch("s", "g"):
            pass
    with pytest.raises(RuntimeError, match="the Nacos naming client is not connected"):
        async with client.keep_registered("s", "g", NacosInstance(host="h", port=1)):
            pass


@pytest.mark.anyio
async def test_sdk_that_the_server_refuses_to_register_an_instance_keeps_what_was_registered(server):
    kept = NacosInstance(host="h", port=1, metadata={"weight": "100"})
    refused = NacosInstance(host="h", port=2)

    async with SdkNacosNamingClient(URL.parse("nacos://n")) as client, client.keep_registered("s", "g", kept):
        [service] = server
        service.refuse = True
        with pytest.raises(NacosError, match=r"cannot register h:2 in s: the server refused it"):
            async with client.keep_registered("s", "g", refused):
                pytest.fail("the instance was not registered")

        service.refuse = False
        assert service.held == {("h", 1): {"weight": "100"}}


@pytest.mark.anyio
async def test_sdk_keeper_whose_instance_the_server_would_not_remove_fails_as_it_exits_and_leaves_the_others(server):
    a, b = NacosInstance(host="h", port=1), NacosInstance(host="h", port=2)

    async with SdkNacosNamingClient(URL.parse("nacos://n")) as client, client.keep_registered("s", "g", a):
        [service] = server
        keeper = client.keep_registered("s", "g", b)
        await keeper.__aenter__()
        service.refuse = True
        with pytest.raises(NacosError, match=r"cannot deregister h:2 from s: the server refused it"):
            await keeper.__aexit__(None, None, None)

        service.refuse = False
        # The instance left out is not registered again by the next one kept.
        async with client.keep_registered("s", "g", NacosInstance(host="h", port=3)):
            assert set(service.held) == {("h", 1), ("h", 3)}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "operation",
    [
        lambda client: client.keep_registered("s", "g", NacosInstance(host="h", port=1)).__aenter__(),
        lambda client: client.watch("s", "g").__aenter__(),
    ],
    ids=["register", "watch"],
)
async def test_sdk_fails_an_operation_the_server_fails_with_nacos_error_that_keeps_the_cause(server, operation):
    failure = NacosException(500, "the server is away")

    async with SdkNacosNamingClient(URL.parse("nacos://n")) as client:
        [service] = server
        service.failure = failure
        with pytest.raises(NacosError, match="the server is away") as raised:
            await operation(client)

    assert raised.value.__cause__ is failure
    assert service.callbacks == []
