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

"""How the services of an application are served on their protocols, through filters that override rules change."""

import logging
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager

import anyio
import attrs

from dubbo.config.exceptions import ConfigError
from dubbo.constants import EXT_PROTOCOL_KEY, IS_EXTRA_KEY
from dubbo.extension import ApplicationScope, ExtensionError
from dubbo.filter import chain_filters, create_service_filters
from dubbo.protocol import Exporter, get_protocol
from dubbo.protocol.local import LocalService
from dubbo.rpc.definition import Service
from dubbo.rpc.invocation import Invocation, Invoker, Result
from dubbo.rpc.server import ServiceInvoker
from dubbo.transport.listener import SharedPort
from dubbo.url import SHARED_PORT, URL
from dubbo.utils.async_ import map_limited

__all__ = ["ExportedService", "export_services"]

_logger = logging.getLogger(__name__)


@attrs.define(frozen=True, kw_only=True)
class ExportedService:
    """A service served on one of its protocols, ready to be registered.

    Attributes:
        name: Name the service is exported with, its interface by default.
        interface: Interface name of the service.
        definition: The contract of the service.
        url: The URL its exporter serves, with the port actually bound.
        reconfigure: What applies to how it serves the parameters that the
            override rules of providers change, all of them each time.
        registries: The URL of each registry to register the service with,
            unless it sets ``register`` to false.
    """

    name: str
    interface: str
    definition: Service
    url: URL
    reconfigure: Callable[[Mapping[str, str]], None]
    registries: Sequence[URL]


@asynccontextmanager
async def export_services(
    urls: Mapping[str, list[URL]],
    services: Mapping[str, Service],
    registries: Mapping[str, Sequence[URL]],
    scope: ApplicationScope,
    *,
    local: Mapping[str, URL] | None = None,
    concurrency: int = 1,
) -> AsyncGenerator[list[ExportedService]]:
    """Serve each of ``services`` with its ``urls`` until the context exits, to be registered with its ``registries``.

    The three are keyed by the names the services are exported with, as is
    ``local``: the URL each service that has one serves the calls of its
    own application with, as a `dubbo.protocol.local.LocalService`.
    Every exporter and local service closes on exit.

    Each serves its calls through the filters its settings add and
    ``service.filter`` names, which follow the override rules that
    `dubbo.registry.provider.register_services` applies.

    Raises:
        dubbo.config.ConfigError: A service cannot be exported as its URL
            configures it.
    """
    exporters: list[Exporter | LocalService] = []
    local = local or {}
    ports: dict[tuple[str | None, int | None], SharedPort] = {}

    async def start(name: str) -> list[ExportedService]:
        service = services[name]
        batch = []
        for url in urls[name]:
            if EXT_PROTOCOL_KEY in url.parameters or IS_EXTRA_KEY in url.parameters:
                # The two protocols of one address find each other through what they share.
                port = ports.setdefault((url.host, url.port), SharedPort())
                url = url.replace(attributes={**url.attributes, SHARED_PORT: port})
            # ty reads the attrs field `url` as leaving the property of `Invoker` abstract.
            try:
                invoker = _Reconfigurable(ServiceInvoker(url=url, service=service), url)  # ty: ignore[abstract-class-instantiation]
                protocol = await get_protocol(url.protocol, scope)
                exporter = await protocol.export(url, service, invoker)
            except (TypeError, ValueError) as error:
                raise ConfigError(f"service {name!r} cannot be exported over {url.protocol}: {error}") from error
            exporters.append(exporter)
            batch.append(
                ExportedService(
                    name=name,
                    interface=service.interface,
                    definition=service,
                    url=exporter.url,
                    reconfigure=invoker.reconfigure,
                    registries=registries[name],
                )
            )
        if name in local:
            url = local[name]
            try:
                invoker = _Reconfigurable(ServiceInvoker(url=url, service=service), url)  # ty: ignore[abstract-class-instantiation]
                exporters.append(LocalService(invoker, service))
            except (TypeError, ValueError) as error:
                raise ConfigError(f"service {name!r} cannot be served locally: {error}") from error
        return batch

    try:
        batches = await map_limited(services, start, concurrency)
        yield [endpoint for batch in batches for endpoint in batch]
    finally:
        # The exporters close together, so that their running calls share one grace period.
        async with anyio.create_task_group() as task_group:
            for exporter in exporters:
                task_group.start_soon(exporter.aclose)


class _Reconfigurable(Invoker):
    """Serves the calls of a service through the filters of its URL with the parameters the override rules change."""

    def __init__(self, service: ServiceInvoker, url: URL) -> None:
        self._service = service
        self._url = url
        self._chain = chain_filters(service, create_service_filters(url))

    @property
    def url(self) -> URL:
        return self._url

    @property
    def available(self) -> bool:
        return self._service.available

    def reconfigure(self, changes: Mapping[str, str]) -> None:
        """Serve the calls from now on through the filters of the URL updated with ``changes``, every parameter the rules change.

        Calls already running finish through the filters they started with.
        Filters that the changed URL cannot create leave those before.
        """
        url = self._url.update_parameters(changes)
        try:
            self._chain = chain_filters(self._service, create_service_filters(url))
        except (ValueError, ExtensionError):
            _logger.warning(
                "Cannot apply the override rules of %s; its calls keep their filters",
                self._url.service_key,
                exc_info=True,
            )

    async def invoke(self, invocation: Invocation) -> Result:
        return await self._chain.invoke(invocation)

    async def aclose(self) -> None:
        await self._service.aclose()
