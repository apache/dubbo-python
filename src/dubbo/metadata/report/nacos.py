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
from typing import Self

import anyio

from dubbo.constants import DEFAULT_ROOT, GROUP_KEY
from dubbo.transport import nacos
from dubbo.url import URL
from dubbo.utils.converters import comma_separated

from ..definition import ServiceDefinition
from ..info import MetadataInfo, reported_metadata
from .base import MetadataReport

__all__ = ["NacosMetadataReport"]

_MAPPING_GROUP = "mapping"
# An application is added to a mapping up to three times, each followed by reads after these seconds that look for
# it, since Nacos serves a write to reads 30 to 500 ms later, and may keep one of several writes that create a
# configuration at once.
_MAPPING_TRIES = 3
_MAPPING_CONFIRM_WAITS = (0.1, 0.2, 0.4)


class NacosMetadataReport(MetadataReport):
    """A ``MetadataReport`` in Nacos configurations.

    The applications that provide an interface are the comma-separated
    names in the configuration whose data id is the interface, in the group
    ``mapping``. The metadata of an application is the JSON in the
    configuration whose data id is the application, in the group named
    after the revision. The client comes from ``get_nacos_config_client``, shared
    with the other users of an equal connection. Registering an application
    in a mapping returns once a read finds it there, and fails with
    ``NacosError`` when none does after a few seconds.
    """

    def __init__(self, url: URL) -> None:
        super().__init__(url)
        self._client: nacos.NacosConfigClient | None = None

    async def publish_service_definition(self, definition: ServiceDefinition) -> None:
        group = self.url.parameters.get(GROUP_KEY, DEFAULT_ROOT)
        await self._connected().update(definition.identifier, group, lambda old: definition.content)

    async def publish_app_metadata(self, metadata: MetadataInfo) -> None:
        client = self._connected()

        content = metadata.to_json()
        await client.update(metadata.app, metadata.revision, lambda current: current or content)

    async def get_app_metadata(self, app: str, revision: str) -> MetadataInfo | None:
        client = self._connected()

        content = await client.get(app, revision)
        return reported_metadata(content, app, revision) if content else None

    async def register_service_app_mapping(self, interface: str, app: str) -> None:
        client = self._connected()

        async def recorded() -> bool:
            return app in comma_separated(await client.get(interface, _MAPPING_GROUP) or "")

        def add(current: str | None) -> str:
            if not current:
                return app
            return current if app in comma_separated(current) else f"{current},{app}"

        for _ in range(_MAPPING_TRIES):
            # An application the mapping already holds is not written again.
            if await recorded():
                return

            # Nacos accepts the write, then may lose it to another that creates the mapping at the same time.
            await client.update(interface, _MAPPING_GROUP, add)
            for wait in _MAPPING_CONFIRM_WAITS:
                await anyio.sleep(wait)
                if await recorded():
                    return

        raise nacos.NacosError(f"cannot keep {app} in the mapping of {interface}: other writes replaced it")

    @asynccontextmanager
    async def subscribe_service_app_mapping(self, interface: str) -> AsyncGenerator[AsyncIterator[frozenset[str]]]:
        client = self._connected()

        async with client.watch(interface, _MAPPING_GROUP) as contents:
            yield (frozenset(comma_separated(content or "")) async for content in contents)

    async def aclose(self) -> None:
        self._client = None

    async def __aenter__(self) -> Self:
        self._client = await nacos.get_nacos_config_client(self.url)
        return self

    def _connected(self) -> nacos.NacosConfigClient:
        if self._client is None:
            raise RuntimeError("the metadata report is not connected")
        return self._client
