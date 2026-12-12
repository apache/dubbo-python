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

from dubbo.protocol.served import (
    ClientPool,
    PooledInvoker,
    ServedExporter,
    ServedService,
    Servers,
    call_within,
)
from dubbo.rpc.invocation import Result
from dubbo.url import URL

pytestmark = pytest.mark.anyio


class _Client:
    available = True

    def __init__(self) -> None:
        self.closed = False

    async def __aenter__(self) -> "_Client":
        return self

    async def aclose(self) -> None:
        self.closed = True


async def test_the_last_share_given_back_closes_a_pooled_client() -> None:
    pool: ClientPool[_Client] = ClientPool()
    first = await pool.acquire("a", _Client)
    second = await pool.acquire("a", _Client)

    await pool.release(first)
    assert second is first
    assert not first.closed

    await pool.release(second)
    assert first.closed
    await pool.aclose()


async def test_a_share_given_back_after_its_client_closed_changes_nothing() -> None:
    pool: ClientPool[_Client] = ClientPool()
    first = await pool.acquire("a", _Client)
    await pool.release(first)

    await pool.release(first)
    replacement = await pool.acquire("a", _Client)

    assert replacement is not first
    assert not replacement.closed
    await pool.aclose()


async def test_a_share_taken_while_a_duplicate_client_closes_keeps_the_shared_one_open() -> None:
    connected = anyio.Event()
    first_share_given_back = anyio.Event()
    shares: list[_Client] = []

    class SlowClient(_Client):
        async def __aenter__(self) -> "SlowClient":
            await connected.wait()
            return self

        async def aclose(self) -> None:
            if self not in shares:
                await first_share_given_back.wait()
            await super().aclose()

    pool: ClientPool[_Client] = ClientPool()

    async def acquire() -> None:
        shares.append(await pool.acquire("a", SlowClient))

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(acquire)
        task_group.start_soon(acquire)
        await anyio.wait_all_tasks_blocked()
        connected.set()
        while not shares:
            await anyio.wait_all_tasks_blocked()

        await pool.release(shares[0])
        first_share_given_back.set()

    assert shares[1] is shares[0]
    assert not shares[0].closed
    await pool.aclose()


async def test_a_closed_pool_closes_its_clients_and_lends_no_more() -> None:
    pool: ClientPool[_Client] = ClientPool()
    client = await pool.acquire("a", _Client)

    await pool.aclose()

    assert client.closed
    with pytest.raises(RuntimeError, match="closed"):
        await pool.acquire("a", _Client)


async def test_closing_the_pool_closes_every_client_even_when_one_fails_to_close() -> None:
    class _Failing(_Client):
        async def aclose(self) -> None:
            await super().aclose()
            raise OSError("cannot close")

    pool: ClientPool[_Client] = ClientPool()
    failing = await pool.acquire("a", _Failing)
    other = await pool.acquire("b", _Client)

    with pytest.raises(OSError, match="cannot close"):
        await pool.aclose()

    assert (failing.closed, other.closed) == (True, True)


async def test_draining_waits_for_a_call_and_not_for_the_calls_its_task_serves_after_it() -> None:
    first = ServedService(interface="A", group="", version="", invoker=SimpleNamespace())
    second = ServedService(interface="B", group="", version="", invoker=SimpleNamespace())
    entered, release, next_entered = anyio.Event(), anyio.Event(), anyio.Event()

    # One task serving one call of each service in turn, as an HTTP/1.1 connection does.
    async def serve() -> None:
        with first.running():
            entered.set()
            await release.wait()
        with second.running():
            next_entered.set()
            await anyio.sleep_forever()

    task = asyncio.create_task(serve())
    await entered.wait()
    drain = asyncio.create_task(first.drain(30))
    await anyio.wait_all_tasks_blocked()
    release.set()
    await next_entered.wait()

    with anyio.fail_after(1):
        await drain
    assert not task.done()
    task.cancel()


async def test_draining_cancels_the_task_of_a_call_still_running_after_the_grace() -> None:
    service = ServedService(interface="A", group="", version="", invoker=SimpleNamespace())
    entered = anyio.Event()

    async def serve() -> None:
        with service.running():
            entered.set()
            await anyio.sleep_forever()

    task = asyncio.create_task(serve())
    await entered.wait()
    start = anyio.current_time()
    await service.drain(1)

    assert (task.cancelled(), anyio.current_time() - start) == (True, pytest.approx(1))


async def test_a_server_needs_a_host_to_listen_on() -> None:
    servers: Servers = Servers()

    with pytest.raises(ValueError, match="a server needs a host to listen on"):
        await servers.serve(URL.parse("tri:///test.Greeter"), lambda: pytest.fail("created"), lambda server: None)


async def test_closing_an_exporter_twice_removes_its_service_once_and_waits_for_its_calls_once() -> None:
    removed: list[ServedService] = []
    service = ServedService(interface="A", group="", version="", invoker=SimpleNamespace())
    server = SimpleNamespace(shutwait=4.0, remove=removed.append)
    exporter = ServedExporter(server=server, service=service, url=URL.parse("tri://127.0.0.1:1/A"))  # ty: ignore[invalid-argument-type]
    entered = anyio.Event()

    async def serve() -> None:
        with service.running():
            entered.set()
            await anyio.sleep_forever()

    task = asyncio.create_task(serve())
    await entered.wait()
    started = anyio.current_time()

    await exporter.aclose()
    await exporter.aclose()

    # The first close waited out the shutwait and cancelled the call; the second did neither.
    assert (removed, task.cancelled(), anyio.current_time() - started) == ([service], True, pytest.approx(4.0))


async def test_a_client_entered_as_its_pool_closes_is_closed_and_not_lent() -> None:
    connected = anyio.Event()
    clients: list[_Client] = []

    class SlowClient(_Client):
        async def __aenter__(self) -> "SlowClient":
            await connected.wait()
            clients.append(self)
            return self

    pool: ClientPool[_Client] = ClientPool()
    failures: list[RuntimeError] = []

    async def acquire() -> None:
        try:
            await pool.acquire("a", SlowClient)
        except RuntimeError as error:
            failures.append(error)

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(acquire)
        await anyio.wait_all_tasks_blocked()
        await pool.aclose()
        connected.set()

    assert [str(error) for error in failures] == ["the client pool is closed"]
    assert [client.closed for client in clients] == [True]


async def test_a_share_taken_while_a_duplicate_client_fails_to_close_is_given_back() -> None:
    connected = anyio.Event()
    shared: list[_Client] = []

    class SlowClient(_Client):
        async def __aenter__(self) -> "SlowClient":
            await connected.wait()
            return self

        async def aclose(self) -> None:
            if shared and self is not shared[0]:
                raise OSError("cannot close")
            await super().aclose()

    pool: ClientPool[_Client] = ClientPool()
    failures: list[OSError] = []

    async def acquire() -> None:
        try:
            shared.append(await pool.acquire("a", SlowClient))
        except OSError as error:
            failures.append(error)

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(acquire)
        task_group.start_soon(acquire)
        await anyio.wait_all_tasks_blocked()
        connected.set()

    [client] = shared
    assert len(failures) == 1
    # One share is left, the first's.
    await pool.release(client)
    assert client.closed
    await pool.aclose()


async def test_a_timeout_the_call_raises_itself_is_not_taken_for_its_deadline() -> None:
    async def call() -> Result:
        raise TimeoutError("inner")

    with pytest.raises(TimeoutError, match="inner"):
        await call_within(60, "greet", call())


async def test_closing_a_pooled_invoker_twice_gives_back_its_share_once() -> None:
    pool: ClientPool[_Client] = ClientPool()
    url = URL(protocol="dubbo", host="127.0.0.1", port=1)
    client = await pool.acquire("a", _Client)
    await pool.acquire("a", _Client)
    invoker = PooledInvoker(url, (client,), pool)

    await invoker.aclose()
    await invoker.aclose()

    assert not client.closed
    await pool.aclose()


async def test_acquiring_a_group_rolls_back_only_its_own_shares_on_failure():
    pool: ClientPool[_Client] = ClientPool()
    url = URL.parse("tri://test:1?shareconnections=3")
    [original] = await pool.connections(url.update_parameters({"shareconnections": "1"}), "endpoint", _Client)
    extra = _Client()
    clients = iter([extra])

    def create():
        if client := next(clients, None):
            return client
        raise OSError("cannot open last connection")

    with pytest.raises(OSError, match="cannot open last"):
        await pool.connections(url, "endpoint", create)
    assert not original.closed
    assert extra.closed
    await pool.release(original)
    assert original.closed


async def test_rotation_skips_lost_connections_and_reuses_them_after_recovery():
    pool: ClientPool[_Client] = ClientPool()
    url = URL.parse("tri://test:1?shareconnections=2")
    connections = await pool.connections(url, "endpoint", _Client)
    invoker = PooledInvoker(url, connections, pool)
    first, second = connections
    first.available = False
    assert invoker.available
    assert invoker._select_client() is second
    first.available = True
    assert invoker._select_client() is first
    await invoker.aclose()
    assert not invoker.available
    assert first.closed
    assert second.closed
