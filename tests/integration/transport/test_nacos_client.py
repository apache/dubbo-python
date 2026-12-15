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
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import anyio
import pytest

from dubbo.extension import ApplicationScope, extensions
from dubbo.transport.nacos import (
    NacosConfigClient,
    NacosError,
    NacosInstance,
    NacosNamingClient,
    get_nacos_config_client,
    get_nacos_naming_client,
)
from dubbo.transport.nacos.asyncnacos import AsyncnacosConfigClient, AsyncnacosNamingClient
from dubbo.transport.nacos.sdk.config import SdkNacosConfigClient
from dubbo.transport.nacos.sdk.naming import SdkNacosNamingClient
from dubbo.url import APPLICATION_SCOPE, URL

pytestmark = pytest.mark.anyio

_each_client_type = pytest.mark.parametrize(
    "client_type",
    [SdkNacosConfigClient, SdkNacosNamingClient, AsyncnacosConfigClient, AsyncnacosNamingClient],
    ids=["nacos-sdk-config", "nacos-sdk-naming", "asyncnacos-config", "asyncnacos-naming"],
)


# The clients connect through the threads of grpcio.
@pytest.mark.real_clock
@_each_client_type
async def test_a_cancelled_connection_leaves_no_task_of_its_client(client_type: type) -> None:
    before = asyncio.all_tasks()

    with anyio.move_on_after(0.2):
        await client_type(URL.parse("nacos://127.0.0.1:1")).__aenter__()
    started = asyncio.all_tasks() - before - {asyncio.current_task()}
    # The SDK starts some tasks without keeping them, such as reading its disk cache; they end by themselves.
    with anyio.move_on_after(1):
        for task in started:
            await asyncio.wait((task,))

    assert [task for task in started if not task.done()] == []


async def _until(values: AsyncIterator[Any], expected: Callable[[Any], bool]) -> Any:
    with anyio.fail_after(10):
        async for value in values:
            if expected(value):
                return value
    raise AssertionError("the values ended")


@pytest.mark.nacos
@pytest.mark.parametrize("ephemeral", [True, False])
async def test_watches_instances_until_none_are_left(nacos_url, ephemeral):
    service, group = f"providers:test.Nacos$Inner{uuid.uuid4().hex}::", "dubbo-test"
    instance = NacosInstance(host="10.9.9.9", port=1234, metadata={"side": "provider"}, ephemeral=ephemeral)

    async with ApplicationScope() as scope:
        client = await get_nacos_naming_client(URL.parse(nacos_url).replace(attributes={APPLICATION_SCOPE: scope}))
        async with client.watch(service, group) as snapshots:
            assert await _until(snapshots, lambda instances: instances == []) == []
            async with client.keep_registered(service, group, instance):
                await _until(snapshots, lambda instances: instances == [instance])
            await _until(snapshots, lambda instances: instances == [])


@pytest.mark.nacos
@pytest.mark.parametrize("old_first", [True, False], ids=["old-first", "new-first"])
async def test_only_the_latest_keeper_at_an_address_can_remove_the_instance(nacos_url, old_first):
    service, group = f"providers:test.Nacos{uuid.uuid4().hex}::", "dubbo-test"
    old = NacosInstance(host="10.9.9.9", port=1234, metadata={"weight": "100"})
    new = NacosInstance(host="10.9.9.9", port=1234, metadata={"weight": "53"})

    async with ApplicationScope() as scope:
        client = await get_nacos_naming_client(URL.parse(nacos_url).replace(attributes={APPLICATION_SCOPE: scope}))
        async with (
            client.watch(service, group) as snapshots,
            AsyncExitStack() as earlier,
            AsyncExitStack() as later,
        ):
            await earlier.enter_async_context(client.keep_registered(service, group, old))
            await _until(snapshots, lambda instances: instances == [old])
            await later.enter_async_context(client.keep_registered(service, group, new))
            if old_first:
                await earlier.aclose()
            await _until(snapshots, lambda instances: instances == [new])

            await later.aclose()
            # Even with the earlier keeper still open, its old metadata must not return.
            await _until(snapshots, lambda instances: instances == [])


@pytest.fixture
async def config(nacos_url, write_nacos_config):
    data_id, group = f"test/{uuid.uuid4().hex}$x", "dubbo-test"
    async with ApplicationScope() as scope:
        client = await get_nacos_config_client(URL.parse(nacos_url).replace(attributes={APPLICATION_SCOPE: scope}))
        yield client, data_id, group

        await write_nacos_config(client, data_id.replace("$", "___").replace("/", "-"), group, None)


@pytest.mark.nacos
async def test_writes_configurations_by_compare_and_set_and_watches_them(config):
    client, data_id, group = config

    async with client.watch(data_id, group) as contents:
        assert await _until(contents, lambda content: content is None) is None
        await client.update(data_id, group, lambda content: (content or "") + "a")
        await _until(contents, lambda content: content == "a")
        await client.update(data_id, group, lambda content: f"{content}b")
        await _until(contents, lambda content: content == "ab")

    assert await client.get(data_id, group) == "ab"


@pytest.mark.nacos
async def test_watch_is_told_of_a_change_at_once_from_its_start(config):
    client, data_id, group = config

    async with client.watch(data_id, group) as contents:
        assert await anext(contents) is None
        await client.update(data_id, group, lambda content: "a")
        # The SDK would send a new listener to the server only at the next of its ticks, five seconds apart.
        with anyio.fail_after(2):
            assert await anext(contents) == "a"


@pytest.mark.nacos
async def test_updates_of_one_configuration_by_many_clients_at_once_all_land(nacos_url, config):
    _, data_id, group = config
    names = [f"client-{number}" for number in range(8)]

    async with AsyncExitStack() as stack:
        clients = []
        for _ in names:
            scope = await stack.enter_async_context(ApplicationScope())
            url = URL.parse(nacos_url).replace(attributes={APPLICATION_SCOPE: scope})
            clients.append(await get_nacos_config_client(url))
        # Nacos may keep one of several writes that create a configuration at once, so it exists before.
        await clients[0].update(data_id, group, lambda content: "start")
        await _until_read(clients[0], data_id, group, lambda content: content == "start")
        with anyio.fail_after(30):
            async with anyio.create_task_group() as tasks:
                for client, name in zip(clients, names, strict=True):
                    tasks.start_soon(client.update, data_id, group, lambda content, name=name: f"{content},{name}")

        stored = await _until_read(clients[0], data_id, group, lambda content: content.count(",") == len(names))

    assert sorted(stored.split(",")) == sorted(["start", *names])


@pytest.mark.nacos
@pytest.mark.parametrize("point", [NacosConfigClient, NacosNamingClient], ids=["config", "naming"])
async def test_a_client_disconnects_without_waiting_for_its_tasks_and_leaves_none(nacos_url, nacos_client, point):
    before = asyncio.all_tasks()

    async with extensions.get(point, nacos_client)(URL.parse(nacos_url)) as client:
        async with client.watch(f"test-{uuid.uuid4().hex}", "dubbo-test") as values:
            await anext(values)
        # As in a client that has run a while: its tasks wait for work.
        await anyio.wait_all_tasks_blocked()
        closing = anyio.current_time()
    elapsed = anyio.current_time() - closing

    # The listen task of the SDK sees that it stops only every five seconds, unless cancelled.
    assert elapsed < 2
    left = asyncio.all_tasks() - before
    # The SDK starts some tasks without keeping them; they end by themselves.
    with anyio.move_on_after(1):
        for task in left:
            await asyncio.wait((task,))
    assert [task for task in left if not task.done()] == []


@asynccontextmanager
async def _naming_clients(nacos_url: str, count: int) -> AsyncGenerator[list[Any]]:
    """Yield ``count`` naming clients of the one Nacos, each of an application of its own, so that each has its own connection."""
    async with AsyncExitStack() as stack:
        clients = []
        for _ in range(count):
            scope = await stack.enter_async_context(ApplicationScope())
            url = URL.parse(nacos_url).replace(attributes={APPLICATION_SCOPE: scope})
            clients.append(await get_nacos_naming_client(url))
        yield clients


@pytest.mark.nacos
async def test_removes_the_instances_of_a_client_when_it_closes(nacos_url):
    service, group = f"providers:test.Nacos{uuid.uuid4().hex}::", "dubbo-test"
    instance = NacosInstance(host="10.9.9.9", port=1234, metadata={"side": "provider"})

    async with _naming_clients(nacos_url, 1) as [watching], watching.watch(service, group) as snapshots:
        keeper = None
        async with _naming_clients(nacos_url, 1) as [owner]:
            keeper = owner.keep_registered(service, group, instance)
            await keeper.__aenter__()
            await _until(snapshots, lambda instances: instances == [instance])
        await _until(snapshots, lambda instances: instances == [])

        # A keeper that exits after its client closed leaves the server as it is.
        await keeper.__aexit__(None, None, None)


@pytest.mark.nacos
async def test_watches_of_one_service_end_one_by_one(nacos_url):
    service, group = f"providers:test.Nacos{uuid.uuid4().hex}::", "dubbo-test"
    first = NacosInstance(host="10.9.9.9", port=1)
    second = NacosInstance(host="10.9.9.9", port=2)

    async with _naming_clients(nacos_url, 2) as [watching, owner], watching.watch(service, group) as kept_watch:
        async with watching.watch(service, group) as ended_watch:
            assert await _until(ended_watch, lambda instances: instances == []) == []
        async with owner.keep_registered(service, group, first):
            await _until(kept_watch, lambda instances: instances == [first])
            async with owner.keep_registered(service, group, second):
                await _until(kept_watch, lambda instances: set(instances) == {first, second})


@pytest.mark.nacos
@pytest.mark.parametrize("port", [1, 2], ids=["replace", "add"])
async def test_instance_that_the_server_refuses_fails_the_keeper_and_leaves_what_was_registered(nacos_url, port):
    service, group = f"providers:test.Nacos{uuid.uuid4().hex}::", "dubbo-test"
    kept = NacosInstance(host="10.9.9.9", port=1, metadata={"side": "provider"})
    # Nacos limits the metadata of an instance to a thousand characters.
    refused = NacosInstance(host="10.9.9.9", port=port, metadata={"methods": "a," * 50000})

    seen: list[NacosInstance] = []

    async with _naming_clients(nacos_url, 2) as [owner, watching]:
        async with owner.keep_registered(service, group, kept):
            with pytest.raises(NacosError, match=rf"cannot register 10\.9\.9\.9:{port} in providers:test\.Nacos"):
                async with owner.keep_registered(service, group, refused):
                    pytest.fail("the instance was not registered")

            async with watching.watch(service, group) as snapshots:
                assert await _until(snapshots, lambda instances: instances == [kept]) == [kept]

        # The instance that went unregistered does not come back with the next one.
        async with (
            owner.keep_registered(service, group, NacosInstance(host="10.9.9.9", port=3)),
            watching.watch(service, group) as snapshots,
        ):
            with anyio.fail_after(10):
                async for instances in snapshots:
                    seen.extend(instances)
                    if [instance.port for instance in instances] == [3]:
                        break

    assert all(instance == kept or instance.port != port for instance in seen)


@pytest.mark.nacos
async def test_watch_follows_a_configuration_through_its_deletion_and_creation(config, write_nacos_config):
    client, data_id, group = config

    async with client.watch(data_id, group) as contents:
        await client.update(data_id, group, lambda content: "first")
        await _until(contents, lambda content: content == "first")

        await write_nacos_config(client, data_id.replace("$", "___").replace("/", "-"), group, None)
        await _until(contents, lambda content: content is None)
        # The update sees that the configuration is gone.
        await client.update(data_id, group, lambda content: (content or "") + "again")
        await _until(contents, lambda content: content == "again")

    assert await _until_read(client, data_id, group, lambda content: content == "again") == "again"


@pytest.mark.nacos
async def test_watches_of_one_configuration_end_one_by_one(config):
    client, data_id, group = config

    async with client.watch(data_id, group) as kept_watch:
        async with client.watch(data_id, group) as ended_watch:
            await client.update(data_id, group, lambda content: "first")
            await _until(ended_watch, lambda content: content == "first")
        await client.update(data_id, group, lambda content: "second")
        await _until(kept_watch, lambda content: content == "second")


async def _until_read(client: Any, data_id: str, group: str, expected: Callable[[str], bool]) -> str:
    """Return the content that ``expected`` accepts, which the server may take a moment to serve after a write."""
    with anyio.fail_after(10):
        while True:
            content = await client.get(data_id, group)
            if content is not None and expected(content):
                return content
            await anyio.sleep(0.05)


# The clients connect through the threads of grpcio.
@pytest.mark.real_clock
@_each_client_type
async def test_a_client_of_a_server_that_is_away_fails_to_connect_and_leaves_no_task(client_type: type) -> None:
    before = asyncio.all_tasks()

    with pytest.raises(NacosError, match=r"cannot connect to Nacos at 127\.0\.0\.1:1"):
        await client_type(URL.parse("nacos://127.0.0.1:1?timeout=300")).__aenter__()

    started = asyncio.all_tasks() - before
    # The SDK starts some tasks without keeping them; they end by themselves.
    with anyio.move_on_after(1):
        for task in started:
            await asyncio.wait((task,))
    assert [task for task in started if not task.done()] == []


@pytest.mark.nacos
async def test_naming_cancelled_at_any_step_raises_only_the_cancellation_and_keeps_its_client_working(
    nacos_url, cancel_at_every_step
):
    service, group = f"providers:test.Nacos{uuid.uuid4().hex}::", "dubbo-test"
    instance = NacosInstance(host="10.9.9.9", port=1)
    other = NacosInstance(host="10.9.9.9", port=2)

    async with _naming_clients(nacos_url, 2) as [owner, watching], watching.watch(service, group) as seen:

        async def run() -> None:
            async with (
                _tasks_ended(),
                owner.keep_registered(service, group, instance),
                owner.watch(service, group) as instances,
            ):
                await _until(instances, lambda instances: instances == [instance])

        async def check(completed: bool) -> None:
            async with owner.keep_registered(service, group, other):
                await _until(seen, lambda instances: other in instances)
            left = await _until(seen, lambda instances: other not in instances)
            # A keeper cancelled as it exits leaves its instance to the connection.
            if completed:
                assert left == []

        await cancel_at_every_step(run, check, sockets=False)


@pytest.mark.nacos
async def test_config_cancelled_at_any_step_raises_only_the_cancellation_and_keeps_its_client_working(
    config, cancel_at_every_step
):
    client, data_id, group = config
    await client.update(data_id, group, lambda content: "first")
    await _until_read(client, data_id, group, lambda content: content == "first")

    def owned(task: asyncio.Task[Any]) -> bool:
        # The SDK's listen loop waits on its queue through asyncio.wait_for, which before Python 3.12 runs each wait
        # as a task of its own.
        return isinstance(client, SdkNacosConfigClient) and _waits_on(
            task, client._connected().grpc_client_proxy.execute_config_listen_channel
        )

    async def run() -> None:
        async with _tasks_ended(owned):
            async with client.watch(data_id, group) as contents:
                await _until(contents, lambda content: content == "first")
            assert await client.get(data_id, group) == "first"

    async def check(completed: bool) -> None:
        assert await client.get(data_id, group) == "first"

    await cancel_at_every_step(run, check, sockets=False, owned=owned)


def _waits_on(task: asyncio.Task[Any], queue: asyncio.Queue[Any]) -> bool:
    coro = task.get_coro()
    frame = getattr(coro, "cr_frame", None)
    return (
        getattr(coro, "__qualname__", None) == "Queue.get" and frame is not None and frame.f_locals.get("self") is queue
    )


@asynccontextmanager
async def _tasks_ended(owned: Callable[[asyncio.Task[Any]], bool] = lambda task: False) -> AsyncGenerator[None]:
    """Wait as the block exits, however it does, for the tasks started in it to end, except those ``owned`` tells.

    A client sends in tasks of its own the requests of what starts or ends, such as a watch, which a check for
    leaked tasks would otherwise catch on their way.
    """
    before = asyncio.all_tasks()
    try:
        yield
    finally:
        with anyio.fail_after(5, shield=True):
            while any(not owned(task) for task in asyncio.all_tasks() - before):
                await anyio.sleep(0.01)
