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

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Self

from dubbo.url import URL
from dubbo.utils import require_optional_dependency

from ..base import NacosInstance, NacosNamingClient
from ..storage import service_name
from .connection import WatchedValues, client_args, translate_errors

with require_optional_dependency("asyncnacos", extra="nacos"):
    from asyncnacos.naming import Instance, NamingClient, ServiceInfo, ServiceInstance

__all__ = ["AsyncnacosNamingClient"]


class AsyncnacosNamingClient(NacosNamingClient):
    """A ``NacosNamingClient`` backed by the naming client of asyncnacos.

    asyncnacos reconnects by itself, and then registers its instances and
    watches again. It registers together the instances of a service that
    its open keepers hold, the one kept last at an address replacing an
    earlier one there for as long as its keeper stays. A keeper that
    exits waits for the server up to the timeout, then leaves the removal
    to asyncnacos, which tries again in the background, as it does at once
    for a keeper that is cancelled. It keeps no data on disk.
    """

    def __init__(self, url: URL) -> None:
        super().__init__(url)
        self._client = NamingClient(**client_args(url))
        self._naming: NamingClient | None = None

    @asynccontextmanager
    async def keep_registered(self, service: str, group: str, instance: NacosInstance) -> AsyncGenerator[None]:
        naming = self._connected()

        async with AsyncExitStack() as stack:
            with translate_errors(f"register {instance.host}:{instance.port} in {service}"):
                registered = Instance(ip=instance.host, port=instance.port, metadata=dict(instance.metadata))
                await stack.enter_async_context(
                    naming.register(service_name(service), registered, group=service_name(group))
                )
            yield

    @asynccontextmanager
    async def watch(self, service: str, group: str) -> AsyncGenerator[AsyncIterator[list[NacosInstance]]]:
        naming = self._connected()

        async with AsyncExitStack() as stack:
            with translate_errors(f"watch {service}"):
                infos = await stack.enter_async_context(
                    naming.subscribe(service_name(service), group=service_name(group), where=_usable)
                )
            yield WatchedValues(infos, _instances)

    async def aclose(self) -> None:
        naming, self._naming = self._naming, None
        if naming is not None:
            await naming.__aexit__(None, None, None)

    async def __aenter__(self) -> Self:
        with translate_errors(f"connect to Nacos at {self.url.address}"):
            self._naming = await self._client.__aenter__()
        return self

    def _connected(self) -> NamingClient:
        if self._naming is None:
            raise RuntimeError("the Nacos naming client is not connected")
        return self._naming


def _usable(instance: ServiceInstance) -> bool:
    return instance.healthy and instance.enabled


def _instances(info: ServiceInfo) -> list[NacosInstance]:
    return [
        NacosInstance(host=instance.ip, port=instance.port, metadata=instance.metadata) for instance in info.instances
    ]
