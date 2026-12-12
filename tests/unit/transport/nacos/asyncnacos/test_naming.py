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

from contextlib import asynccontextmanager

import anyio
import asyncnacos
import pytest
from asyncnacos.naming import ServiceInfo, ServiceInstance

from dubbo.transport.nacos import NacosError, NacosInstance
from dubbo.transport.nacos.asyncnacos import AsyncnacosNamingClient, naming
from dubbo.url import URL

pytestmark = pytest.mark.anyio


class _Naming:
    """A naming client of asyncnacos that records what it holds, and fails once with what it is told."""

    def __init__(self):
        self.exits = 0
        # The instances registered of each service and group, and the services followed.
        self.registered = {}
        self.subscribed = []
        self.instances = ()
        self.failure = None

    def register(self, service, *instances, group):
        self._refuse()

        @asynccontextmanager
        async def registering():
            self._fail()
            self.registered[service, group] = [(each.ip, each.port, each.metadata) for each in instances]
            try:
                yield
            finally:
                del self.registered[service, group]

        return registering()

    def subscribe(self, service, *, group, where):
        self._refuse()

        async def infos():
            yield ServiceInfo(service=service, group=group, instances=tuple(filter(where, self.instances)))
            await anyio.sleep_forever()

        @asynccontextmanager
        async def subscribing():
            self._fail()
            self.subscribed.append((service, group))
            try:
                yield infos()
            finally:
                self.subscribed.remove((service, group))

        return subscribing()

    async def __aenter__(self):
        self._fail()
        return self

    async def __aexit__(self, *exc_info):
        self.exits += 1

    def _refuse(self):
        """Raise a refusal as the call is made, as asyncnacos checks its arguments."""
        if isinstance(self.failure, ValueError):
            self._fail()

    def _fail(self):
        failure, self.failure = self.failure, None
        if failure is not None:
            raise failure


@pytest.fixture
def server(monkeypatch):
    fake = _Naming()
    monkeypatch.setattr(naming, "NamingClient", lambda **args: fake)
    return fake


async def test_asyncnacos_keeps_an_instance_under_names_with_dollar_signs_replaced_until_its_keeper_exits(server):
    instance = NacosInstance(host="h", port=1, metadata={"side": "provider"})

    client = AsyncnacosNamingClient(URL.parse("nacos://n"))
    async with client, client.keep_registered("providers:Outer$Inner::", "a$b", instance):
        kept = dict(server.registered)

    assert kept == {("providers:Outer___Inner::", "a___b"): [("h", 1, {"side": "provider"})]}
    assert server.registered == {}


async def test_asyncnacos_watch_yields_the_healthy_enabled_instances_first_and_stops_following_as_it_exits(server):
    server.instances = (
        ServiceInstance(ip="h", port=1, metadata={"a": "b"}),
        ServiceInstance(ip="h", port=2, healthy=False),
        ServiceInstance(ip="h", port=3, enabled=False),
    )

    client = AsyncnacosNamingClient(URL.parse("nacos://n"))
    async with client, client.watch("Outer$Inner", "a$b") as snapshots:
        with anyio.fail_after(5):
            first = await anext(snapshots)
        followed = list(server.subscribed)

    assert first == [NacosInstance(host="h", port=1, metadata={"a": "b"})]
    assert (followed, server.subscribed) == ([("Outer___Inner", "a___b")], [])


@pytest.mark.parametrize(
    "failure",
    [asyncnacos.UnavailableError("the server is away"), asyncnacos.ServerError("refused"), ValueError("a bad group")],
    ids=["unavailable", "refused", "refused-before-sending"],
)
@pytest.mark.parametrize(
    ("operation", "action"),
    [
        (lambda client: client.keep_registered("s", "g", NacosInstance(host="h", port=1)), "register h:1 in s"),
        (lambda client: client.watch("s", "g"), "watch s"),
    ],
    ids=["keep", "watch"],
)
async def test_asyncnacos_fails_to_enter_what_asyncnacos_fails_with_nacos_error_that_keeps_the_cause(
    server, operation, action, failure
):
    async with AsyncnacosNamingClient(URL.parse("nacos://n")) as client:
        server.failure = failure
        with pytest.raises(NacosError, match=f"cannot {action}: {failure}") as raised:
            async with operation(client):
                pytest.fail("the context was entered")

    assert raised.value.__cause__ is failure
    assert (server.registered, server.subscribed) == ({}, [])


async def test_asyncnacos_raises_the_failure_of_the_block_of_a_keeper_or_a_watch_as_it_is(server):
    failure = ValueError("of the block")

    async with AsyncnacosNamingClient(URL.parse("nacos://n")) as client:
        with pytest.raises(ValueError, match="of the block") as raised:
            async with client.keep_registered("s", "g", NacosInstance(host="h", port=1)), client.watch("s", "g"):
                raise failure

    assert raised.value is failure
    assert (server.registered, server.subscribed) == ({}, [])


async def test_asyncnacos_that_cannot_connect_fails_with_nacos_error_and_stays_closed(server):
    server.failure = asyncnacos.UnavailableError("No naming server was ready within 3.0 s")
    client = AsyncnacosNamingClient(URL.parse("nacos://n:8848"))

    with pytest.raises(NacosError, match=r"cannot connect to Nacos at n:8848: No naming server was ready"):
        await client.__aenter__()
    await client.aclose()

    assert server.exits == 0
    with pytest.raises(RuntimeError, match="the Nacos naming client is not connected"):
        async with client.watch("s", "g"):
            pass
    with pytest.raises(RuntimeError, match="the Nacos naming client is not connected"):
        async with client.keep_registered("s", "g", NacosInstance(host="h", port=1)):
            pass


async def test_asyncnacos_that_is_closed_twice_disconnects_once(server):
    client = await AsyncnacosNamingClient(URL.parse("nacos://n")).__aenter__()

    await client.aclose()
    await client.aclose()

    assert server.exits == 1
