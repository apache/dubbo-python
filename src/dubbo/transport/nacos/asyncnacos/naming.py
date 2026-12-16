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

import logging
import math
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Self
from weakref import WeakValueDictionary

import anyio

from dubbo.url import URL
from dubbo.utils import release_scope, require_optional_dependency

from ..base import NacosInstance, NacosNamingClient
from ..storage import service_name
from .connection import WatchedValues, client_args, translate_errors

with require_optional_dependency("asyncnacos", extra="nacos"):
    import asyncnacos
    from asyncnacos.naming import Instance, NamingClient, ServiceInfo, ServiceInstance

__all__ = ["AsyncnacosNamingClient"]

_logger = logging.getLogger(__name__)


class AsyncnacosNamingClient(NacosNamingClient):
    """A ``NacosNamingClient`` backed by the naming client of asyncnacos.

    asyncnacos reconnects by itself, and then registers its instances and
    watches again. It registers together the instances of a service that
    its open keepers hold, the one kept last at an address replacing an
    earlier one there even after the new keeper exits. A keeper that
    exits waits for the server up to the timeout, then leaves the removal
    to asyncnacos, which tries again in the background, as it does at once
    for a keeper that is cancelled. Persistent instances are registered and
    deregistered one by one, and a keeper that exits removes its instance
    unless a later keeper at the address has replaced it. It keeps no data
    on disk.
    """

    def __init__(self, url: URL) -> None:
        super().__init__(url)
        self._client = NamingClient(**client_args(url))
        self._naming: NamingClient | None = None
        self._ephemeral: dict[tuple[str, str, str, int], AsyncExitStack] = {}
        self._registering: WeakValueDictionary[tuple[str, str, str, int], anyio.Lock] = WeakValueDictionary()
        # The keeper and the instance of each persistent address, as the server holds them, by service and group.
        self._persistent: dict[tuple[str, str, str, int], tuple[object, Instance]] = {}
        self._persisting = anyio.Lock()

    @asynccontextmanager
    async def keep_registered(self, service: str, group: str, instance: NacosInstance) -> AsyncGenerator[None]:
        naming = self._connected()

        if not instance.ephemeral:
            async with self._keep_persistent(naming, service, group, instance):
                yield
            return

        name, group_name = service_name(service), service_name(group)
        address = (name, group_name, instance.host, instance.port)
        async with AsyncExitStack() as stack:
            async with self._registering.setdefault(address, anyio.Lock()):
                with translate_errors(f"register {instance.host}:{instance.port} in {service}"):
                    registered = Instance(ip=instance.host, port=instance.port, metadata=dict(instance.metadata))
                    await stack.enter_async_context(naming.register(name, registered, group=group_name))

                # asyncnacos restores a previous registration when its replacement exits.
                # Retire it only after the server has accepted the new registration.
                previous = self._ephemeral.pop(address, None)
                if previous is not None:
                    await previous.aclose()
                self._ephemeral[address] = stack
            try:
                yield
            finally:
                if self._ephemeral.get(address) is stack:
                    del self._ephemeral[address]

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

    @asynccontextmanager
    async def _keep_persistent(
        self, naming: NamingClient, service: str, group: str, instance: NacosInstance
    ) -> AsyncGenerator[None]:
        name, group_name = service_name(service), service_name(group)
        address = (name, group_name, instance.host, instance.port)
        registered = Instance(ip=instance.host, port=instance.port, metadata=dict(instance.metadata))
        keeper = object()
        action = f"register {instance.host}:{instance.port} in {service}"

        async with self._persisting:
            before = self._persistent.get(address)
            with translate_errors(action):
                try:
                    await naming.register_persistent(name, registered, group=group_name)
                except (asyncnacos.UnansweredError, anyio.get_cancelled_exc_class()):
                    # The server may hold the instance: it holds again what it held before, as far as it can.
                    await _undo(naming, name, group_name, registered, before and before[1], action)
                    raise
            self._persistent[address] = (keeper, registered)

        try:
            yield
        finally:
            async with self._persisting:
                # A keeper replaced at its address leaves the instance to the one that replaced it.
                if self._persistent.get(address, (None,))[0] is keeper:
                    del self._persistent[address]
                    with translate_errors(f"deregister {instance.host}:{instance.port} from {service}"):
                        await naming.deregister_persistent(name, registered, group=group_name)

    def _connected(self) -> NamingClient:
        if self._naming is None:
            raise RuntimeError("the Nacos naming client is not connected")
        return self._naming


def _usable(instance: ServiceInstance) -> bool:
    return instance.healthy and instance.enabled


def _instances(info: ServiceInfo) -> list[NacosInstance]:
    return [
        NacosInstance(host=instance.ip, port=instance.port, ephemeral=instance.ephemeral, metadata=instance.metadata)
        for instance in info.instances
    ]


async def _undo(
    naming: NamingClient, service: str, group: str, registered: Instance, before: Instance | None, action: str
) -> None:
    """Register ``before`` again, or deregister ``registered`` if there was none, logging a failure."""
    # asyncnacos bounds each request by its timeout.
    with release_scope(math.inf):
        try:
            if before is None:
                await naming.deregister_persistent(service, registered, group=group)
            else:
                await naming.register_persistent(service, before, group=group)
        except Exception:
            _logger.warning("Cannot undo the attempt to %s", action, exc_info=True)
