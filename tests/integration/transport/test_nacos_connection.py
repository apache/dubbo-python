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

import sys
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import anyio
import pytest
from v2.nacos import ConfigParam

from dubbo.extension import ApplicationScope
from dubbo.transport.nacos import NacosError, NacosInstance, get_nacos_config_client, get_nacos_naming_client
from dubbo.transport.nacos.sdk.config import SdkNacosConfigClient
from dubbo.url import APPLICATION_SCOPE, URL

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.nacos,
    pytest.mark.skipif(
        sys.version_info < (3, 12),
        reason="grpcio leaves the request stream of a lost connection to the garbage collector, which Python 3.11 "
        "fails to close",
    ),
]

# The SDK finds that it lost its connection, and watches its configurations again, within half a minute.
_RECONNECTION = 60


@asynccontextmanager
async def _clients(get_client: Callable[[URL], Any], *addresses: str) -> AsyncGenerator[list[Any]]:
    """Yield a client of each address, of an application of its own, so that each has its own connection."""
    async with AsyncExitStack() as stack:
        clients = []
        for address in addresses:
            scope = await stack.enter_async_context(ApplicationScope())
            clients.append(
                await get_client(URL.parse(f"nacos://{address}").replace(attributes={APPLICATION_SCOPE: scope}))
            )
        yield clients


async def _until(values: AsyncIterator[Any], expected: Callable[[Any], bool], seconds: float = 10) -> Any:
    with anyio.fail_after(seconds):
        async for value in values:
            if expected(value):
                return value
    raise AssertionError("the values ended")


async def test_a_config_watch_and_its_client_keep_working_after_the_connection_is_lost_and_found_again(
    nacos, nacos_proxy
):
    data_id, group = f"test-{uuid.uuid4().hex}", "dubbo-test"

    async with _clients(get_nacos_config_client, nacos_proxy.address, nacos) as [through_proxy, direct]:
        await direct.update(data_id, group, lambda content: "first")
        async with through_proxy.watch(data_id, group) as contents:
            await _until(contents, lambda content: content == "first")

            nacos_proxy.drop()
            await direct.update(data_id, group, lambda content: "second")
            await _until(contents, lambda content: content == "second", _RECONNECTION)

            # While the server is away, operations fail as `NacosError`; its change is told once it is back.
            nacos_proxy.cut()
            await direct.update(data_id, group, lambda content: "third")
            with pytest.raises(NacosError):
                await through_proxy.get(data_id, group)
            with pytest.raises(NacosError):
                await through_proxy.update(data_id, group, lambda content: "never")
            nacos_proxy.restore()
            await _until(contents, lambda content: content == "third", _RECONNECTION)

            with anyio.fail_after(_RECONNECTION):
                while True:
                    try:
                        await through_proxy.update(data_id, group, lambda content: f"{content}, fourth")
                        break
                    except NacosError:
                        await anyio.sleep(0.2)
            await _until(contents, lambda content: content == "third, fourth")

        assert isinstance(direct, SdkNacosConfigClient)
        await direct._connected().remove_config(ConfigParam(data_id=data_id, group=group))


async def test_an_instance_and_its_watch_stay_registered_after_the_connection_is_lost_and_found_again(
    nacos, nacos_proxy
):
    service, group = f"providers:test.Nacos{uuid.uuid4().hex}::", "dubbo-test"
    mine = NacosInstance(host="10.9.9.9", port=1, metadata={"side": "provider"})
    other = NacosInstance(host="10.9.9.9", port=2)

    async with (
        _clients(get_nacos_naming_client, nacos_proxy.address, nacos) as [through_proxy, direct],
        direct.watch(service, group) as seen_by_others,
        through_proxy.watch(service, group) as seen_by_it,
        through_proxy.keep_registered(service, group, mine),
    ):
        await _until(seen_by_others, lambda instances: instances == [mine])

        # The server drops the instances of a connection as it ends, and the client registers them again as soon as
        # it connects again.
        nacos_proxy.cut()
        await _until(seen_by_others, lambda instances: instances == [])
        nacos_proxy.restore()
        await _until(seen_by_others, lambda instances: instances == [mine])

        async with direct.keep_registered(service, group, other):
            await _until(seen_by_it, lambda instances: set(instances) == {mine, other})
