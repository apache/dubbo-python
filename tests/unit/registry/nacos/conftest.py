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
from contextlib import asynccontextmanager
from typing import ClassVar, Self

import anyio
import attrs
import pytest

from dubbo.extension import extensions
from dubbo.transport.nacos import NacosInstance, NacosNamingClient
from dubbo.url import URL
from dubbo.utils import Latest


@attrs.define
class MemoryNacos:
    """The services of the naming client ``memory``, which every client created for it shares, and what is open on them."""

    # The instances kept registered of each service and group, by host and port.
    kept: dict[tuple[str, str], dict[tuple[str, int], NacosInstance]] = attrs.field(factory=dict)
    # The service and group of each watch that is open.
    watching: list[tuple[str, str]] = attrs.field(factory=list)
    clients: list["MemoryNamingClient"] = attrs.field(factory=list)
    # The seconds that the watch of a service takes to tell its first instances, by service.
    delays: dict[str, float] = attrs.field(factory=dict)
    # The error that watching a service raises, by service.
    failures: dict[str, Exception] = attrs.field(factory=dict)
    _latest: dict[tuple[str, str], Latest[list[NacosInstance]]] = attrs.field(factory=dict)

    def snapshots(self, service: str, group: str) -> Latest[list[NacosInstance]]:
        latest = self._latest.get((service, group))
        if latest is None:
            latest = self._latest[service, group] = Latest()
            latest.publish(list(self.kept.get((service, group), {}).values()))
        return latest

    def publish(self, service: str, group: str, instances: list[NacosInstance]) -> None:
        """Tell the watches of ``service`` that it holds ``instances``, as other clients would have registered them."""
        self.snapshots(service, group).publish(instances)

    def refresh(self, service: str, group: str) -> None:
        self.snapshots(service, group).publish(list(self.kept.get((service, group), {}).values()))


class MemoryNamingClient(NacosNamingClient):
    _nacos: ClassVar[MemoryNacos]

    def __init__(self, url: URL) -> None:
        super().__init__(url)
        self.closed = False

    @asynccontextmanager
    async def keep_registered(self, service: str, group: str, instance: NacosInstance) -> AsyncGenerator[None]:
        nacos, address = self._nacos, (instance.host, instance.port)

        await anyio.sleep(0)
        nacos.kept.setdefault((service, group), {})[address] = instance
        nacos.refresh(service, group)
        try:
            yield
        finally:
            nacos.kept[service, group].pop(address, None)
            if not nacos.kept[service, group]:
                del nacos.kept[service, group]
            nacos.refresh(service, group)

    @asynccontextmanager
    async def watch(self, service: str, group: str) -> AsyncGenerator[AsyncIterator[list[NacosInstance]]]:
        nacos = self._nacos

        await anyio.sleep(0)
        if service in nacos.failures:
            raise nacos.failures[service]
        nacos.watching.append((service, group))
        try:

            async def snapshots() -> AsyncIterator[list[NacosInstance]]:
                await anyio.sleep(nacos.delays.get(service, 0))
                async for instances in nacos.snapshots(service, group):
                    yield instances

            yield snapshots()
        finally:
            nacos.watching.remove((service, group))

    async def aclose(self) -> None:
        self.closed = True

    async def __aenter__(self) -> Self:
        self._nacos.clients.append(self)
        return self


@pytest.fixture
def memory_nacos(isolated_extensions) -> MemoryNacos:
    """The naming client ``memory``, registered on the shared extensions, and what its clients hold."""
    nacos = MemoryNacos()

    class Client(MemoryNamingClient):
        _nacos = nacos

    extensions.register(NacosNamingClient, "memory", Client)
    return nacos
