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

"""How the services of an application are served and registered: by interface, and through the application instance."""

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from typing import cast

import anyio
import attrs

from dubbo.cluster.configurator import Overrides
from dubbo.config import DubboConfig
from dubbo.config.urls import internal_service_urls
from dubbo.constants import (
    APPLICATION_KEY,
    CYCLE_REPORT_INTERVAL_KEY,
    CYCLE_REPORT_KEY,
    DEFAULT_METADATA_TYPE,
    DEFAULT_UNREGISTER_WAIT,
    DUBBO_VERSION,
    DUBBO_VERSION_KEY,
    EXT_PROTOCOL_KEY,
    GROUP_KEY,
    INTERFACE_KEY,
    IS_EXTRA_KEY,
    PREFERRED_PROTOCOL_KEY,
    RELEASE_KEY,
    REPORT_DEFINITION_KEY,
    REPORT_METADATA_KEY,
    SIDE_KEY,
    SYNC_REPORT_KEY,
    TIMESTAMP_KEY,
    VERSION_KEY,
)
from dubbo.extension import ApplicationScope
from dubbo.metadata import MetadataInfo, MetadataReport, MetadataType, ServiceInfo, get_metadata_report
from dubbo.metadata.definition import ServiceDefinition
from dubbo.metadata.instance import instance_metadata
from dubbo.metadata.service.server import LocalMetadata
from dubbo.protocol.exported import DelayedExport, ExportedService
from dubbo.url import ADVERTISED_PORT, URL
from dubbo.utils import KeptContexts, Latest, backoff, create_background_task_group
from dubbo.utils.converters import boolean, positive_milliseconds

from .base import (
    InstanceRegistry,
    InterfaceRegistry,
    RegistryMode,
    ServiceInstance,
    get_instance_registry,
    get_interface_registry,
    registry_mode,
)
from .registration import (
    RELEASE,
    accepts_service,
    provider_url,
    registered_host,
    registered_provider_url,
    registers,
    registration_time,
    with_extra_keys,
)
from .retry import Deferred, check_center, report_url, retry_report

__all__ = ["register_services"]

_logger = logging.getLogger(__name__)


@asynccontextmanager
async def register_services(
    config: DubboConfig,
    services: Sequence[ExportedService],
    scope: ApplicationScope,
    *,
    consumer_registries: Sequence[URL] = (),
    delayed: Sequence[DelayedExport] = (),
    on_export: Callable[[tuple[URL, ...]], None] | None = None,
) -> AsyncGenerator[tuple[URL, ...]]:
    """Register ``services`` of the application of ``scope`` with their registries until the context exits.

    It holds the initial URLs of the MetadataService. Each delayed export
    joins the existing registrations and updates the same instance. The
    optional callback receives all bound URLs when they change.

    A service registers only where both the registry and the service
    allow registration and the registry accepts its protocol. In those that
    register by interface, the URL of each service is registered, with the
    parameters consumers take. In those that register instances, the
    application registers one instance whose metadata lists those URLs, and
    records that it provides each interface; with ``local`` metadata, the
    first such instance starts serving the MetadataService on the server of
    the services, as `dubbo.metadata.service.server.LocalMetadata` does.
    The URLs carry ``application.advertised_host`` and the advertised port
    of their protocol, else of the application, when set. A registry URL
    also gets the parameters of the services that its ``extra-keys`` name;
    with ``simplified=true``, it gets only those and the parameters
    consumers need.

    With a configuration center, the override rules of the providers change
    the registered URLs, and each change registers them again; a failure to
    register them is logged and tried again. Each change, and the rules at
    the start, also reach how the services serve, through ``reconfigure``,
    those registered nowhere too.
    When the context exits without an error, it waits
    ``shutdown.unregister_wait`` after unregistering, if it registered
    anything.

    Raises:
        ConfigError: Metadata is ``local`` but no service is served over tri or dubbo.
        ValueError: A parameter of a registry is invalid.
        ZookeeperError: A ZooKeeper registry cannot be reached.
    """
    application = config.application
    async with AsyncExitStack() as stack:
        # 1. The URL each service publishes, under the override rules of its configuration center.
        changes: Latest[None] = Latest()
        published: list[_Published] = []

        async def prepare(service: ExportedService, rules: AsyncExitStack) -> None:
            # A service registered nowhere still follows the override rules of its configuration center.
            registries = [registry for registry in service.registries if accepts_service(registry, service.url)]
            url = provider_url(service)
            if registries:
                url = url.replace(
                    host=await registered_host(application.advertised_host or service.url.host, registries),
                    port=_advertised_port(service.url),
                )
            overrides = await rules.enter_async_context(Overrides(url, "provider", lambda: changes.publish(None)))
            published.append(_Published(service=service, url=url, registries=registries, overrides=overrides))

        for service in services:
            await prepare(service, stack)

        def reconfigure() -> None:
            for each in published:
                each.reconfigure()

        # 2. The MetadataService, in a stack of its own entered before the registrations: it serves until the instances
        # that point to it have left their registries.
        metadata = LocalMetadata(
            internal_service_urls(
                config, [service.name for service in services] + [entry.name for entry in delayed], scope
            ),
            await stack.enter_async_context(AsyncExitStack()),
            only_v2=bool(application.only_use_metadata_v2),
        )
        keepers = await stack.enter_async_context(create_background_task_group())
        # Cancelled after the callbacks below have released every registration.
        stack.callback(keepers.cancel_scope.cancel)
        kept = KeptContexts(keepers)
        # 3. One registration for each registry and each way it registers: by interface, by instance, or both.
        metadata_type = MetadataType(application.metadata_type or DEFAULT_METADATA_TYPE)
        registrations: list[_InterfaceRegistration | _InstanceRegistration] = []
        centers = dict.fromkeys(registry for each in published for registry in each.registries)
        centers.update(
            dict.fromkeys(
                registry
                for entry in delayed
                for registry in entry.registries
                if any(accepts_service(registry, url) for url in entry.urls)
            )
        )
        for registry in centers:
            mode = registry_mode(registry)
            if mode is not RegistryMode.INSTANCE:
                registrations.append(_InterfaceRegistration(registry=registry, kept=kept))
            if mode is not RegistryMode.INTERFACE:
                registrations.append(
                    _InstanceRegistration(
                        registry=registry,
                        metadata_type=metadata_type,
                        metadata=metadata,
                        mapping_retry_interval=application.mapping_retry_interval,
                        kept=kept,
                    )
                )

        if not services and not delayed and application.register_consumer and application.name:
            registrations.extend(
                _InstanceRegistration(
                    registry=registry,
                    metadata_type=MetadataType.LOCAL,
                    metadata=metadata,
                    kept=kept,
                    consumer=application.name,
                    advertised_host=application.advertised_host,
                )
                for registry in consumer_registries
                if registers(registry) and registry_mode(registry) is not RegistryMode.INTERFACE
            )

        definitions = [
            _Definitions(registry=registry)
            for registry in centers
            if report_url(registry).get_parameter(REPORT_DEFINITION_KEY, boolean, False)
        ]

        async def register() -> None:
            pending = None
            for report in definitions:
                try:
                    await report.update(published)
                except Deferred as error:
                    pending = error
            for registration in registrations:
                registry = registration.registry
                urls = [
                    url for each in published if registry in each.registries for url in each.registered_urls(registry)
                ]
                if not urls and not (isinstance(registration, _InstanceRegistration) and registration.consumer):
                    continue
                try:
                    await registration.register(urls)
                except Deferred as error:
                    # An unavailable optional center must not prevent publication to the next one.
                    pending = error
            # Only the revisions of registered instances stay served.
            metadata.retain(
                {
                    registration.revision
                    for registration in registrations
                    if isinstance(registration, _InstanceRegistration) and registration.revision is not None
                }
            )
            if on_export is not None:
                on_export((*(each.service.url for each in published), *metadata.urls))
            if pending is not None:
                raise pending

        # 4. Register now, unregister on exit, and register again on each change of the rules.
        for registration in registrations:
            stack.push_async_callback(registration.unregister)
        reconfigure()
        retry_after = None
        try:
            await register()
        except Deferred as error:
            _logger.warning("%s, retrying registration in the background", error)
            retry_after = error.retry_after or 0.0

        task_group = await stack.enter_async_context(create_background_task_group())
        stack.callback(task_group.cancel_scope.cancel)
        task_group.start_soon(_register_on_change, changes, reconfigure, register, retry_after)
        for report in definitions:
            task_group.start_soon(report.follow)
        for registration in registrations:
            if isinstance(registration, _InstanceRegistration) and not registration.consumer:
                center = report_url(registration.registry)
                if center.get_parameter(CYCLE_REPORT_KEY, boolean, False):
                    period = center.get_parameter(CYCLE_REPORT_INTERVAL_KEY, positive_milliseconds, 86400.0)
                    task_group.start_soon(registration.repeat_report, period)
                if registration.copy_in_background:
                    task_group.start_soon(registration.copy_reports)

        async def start_delayed() -> None:
            # Bind in deadline order. Only the change loop writes to the registries.
            started = anyio.current_time()
            # Each watch closes in the task that entered its cancel scope.
            async with AsyncExitStack() as rules:
                for entry in sorted(delayed, key=lambda item: item.delay):
                    await anyio.sleep_until(started + entry.delay)
                    for service in await entry.start():
                        await prepare(service, rules)
                    changes.publish(None)
                await anyio.sleep_forever()

        if delayed:
            task_group.start_soon(start_delayed)
        yield metadata.urls

    # Consumers stop calling once they notice, while the services still serve.
    if any(each.registries for each in published):
        wait = config.shutdown.unregister_wait
        await anyio.sleep(DEFAULT_UNREGISTER_WAIT if wait is None else wait)


@attrs.define(frozen=True, kw_only=True)
class _Published:
    """The URL a service registers before the override rules, the registries it registers with, and its rules."""

    service: ExportedService
    url: URL
    registries: list[URL]
    overrides: Overrides

    def registered_urls(self, registry: URL) -> list[URL]:
        """Register each Triple name at its own path with the same extra keys and override rules."""
        url = with_extra_keys(self.url, self.service.url, registry)
        if EXT_PROTOCOL_KEY in url.parameters or IS_EXTRA_KEY in url.parameters:
            other = "tri" if url.protocol == "dubbo" else "dubbo"
            if not accepts_service(registry, self.service.url.replace(protocol=other)):
                # This center publishes just one of the two protocols.
                hidden = {EXT_PROTOCOL_KEY, IS_EXTRA_KEY, PREFERRED_PROTOCOL_KEY}
                url = url.replace(parameters={k: v for k, v in url.parameters.items() if k not in hidden})
        url = self.overrides.configure([url])[0]
        urls = [registered_provider_url(url, registry)]
        alias = self.service.definition.java_interface
        if url.protocol == "tri" and alias and alias != self.service.interface:
            # Java indexes ServiceInfo by path before matching its interface.
            path = alias if url.path == self.service.interface else url.path
            java = url.replace(path=path).update_parameters({INTERFACE_KEY: alias})
            urls.append(registered_provider_url(java, registry))
        return urls

    def reconfigure(self) -> None:
        """Apply to how the service serves the parameters that the override rules change."""
        configured = self.overrides.configure([self.url])[0].parameters
        self.service.reconfigure(
            {key: value for key, value in configured.items() if self.url.parameters.get(key) != value}
        )


@attrs.define(kw_only=True)
class _Definitions:
    """The latest provider signatures at a report center, independent of discovery mode."""

    registry: URL
    current: dict[str, ServiceDefinition] = attrs.field(factory=dict)
    changed: anyio.Event = attrs.field(factory=anyio.Event)
    lock: anyio.Lock = attrs.field(factory=anyio.Lock)

    async def update(self, published: Sequence[_Published]) -> None:
        values = {}
        for each in published:
            if self.registry not in each.registries:
                continue
            for url in each.registered_urls(self.registry):
                definition = ServiceDefinition.from_service(each.service.definition, url)
                values.setdefault(definition.identifier, definition)
        if not values:
            return
        if report_url(self.registry).get_parameter(SYNC_REPORT_KEY, boolean, False):
            if self.current != values:
                async with self.lock:
                    await self._write(values)
                    self.current = values
        elif self.current != values:
            self.current = values
            self.changed.set()

    async def _write(self, values: dict[str, ServiceDefinition]) -> None:
        report = await retry_report(self.registry, partial(get_metadata_report, self.registry))
        for definition in values.values():
            await retry_report(self.registry, partial(report.publish_service_definition, definition))

    async def follow(self) -> None:
        center = report_url(self.registry)
        period = None
        if center.get_parameter(CYCLE_REPORT_KEY, boolean, False):
            period = center.get_parameter(CYCLE_REPORT_INTERVAL_KEY, positive_milliseconds, 86400.0)
        while True:
            with anyio.move_on_after(period):
                await self.changed.wait()
            self.changed = anyio.Event()
            if not self.current:
                continue
            for delay in backoff():
                try:
                    async with self.lock:
                        await self._write(self.current)
                except Exception:
                    _logger.warning("Cannot publish provider definitions, retrying", exc_info=True)
                    with anyio.move_on_after(delay):
                        await self.changed.wait()
                    if self.changed.is_set():
                        break
                else:
                    break


async def _register_on_change(
    changes: Latest[None],
    reconfigure: Callable[[], None],
    register: Callable[[], Awaitable[None]],
    retry_after: float | None = None,
) -> None:
    """Call ``reconfigure`` at each change of the override rules, and ``register`` until it succeeds with the rules in force.

    One ``register`` runs at a time and is never cancelled for a change: a
    write to a registry may still happen once cancelled, unaccounted for.
    The changes that come while it runs are registered together once it
    ends. A failure is tried again after a delay, or at once when the rules
    change meanwhile.
    """
    wanted = anyio.Event()

    async def follow_changes() -> None:
        async for _ in changes:
            reconfigure()
            wanted.set()

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(follow_changes)
        delays = backoff()
        if retry_after is not None:
            with anyio.move_on_after(retry_after):
                await wanted.wait()
            wanted.set()
        while True:
            # 1. Wait for a change, which this registration covers with those before it.
            await wanted.wait()
            wanted = anyio.Event()
            try:
                await register()
            except Exception as error:
                # 2. Failed: try again after the delay, or as soon as the rules change.
                delay = (error.retry_after if isinstance(error, Deferred) else None) or next(delays)
                _logger.warning(
                    "Cannot register the services as their override rules changed; trying again in %.1f seconds",
                    delay,
                    exc_info=True,
                )
                with anyio.move_on_after(delay):
                    await wanted.wait()
                wanted.set()
            else:
                delays = backoff()


@attrs.define(kw_only=True, eq=False)
class _InterfaceRegistration:
    """The URLs of the services registered with a registry that registers by interface."""

    registry: URL
    client: InterfaceRegistry | None = None
    kept: KeptContexts
    # What releases each URL registered, in the order they were.
    registered: dict[URL, Callable[[], Awaitable[None]]] = attrs.field(factory=dict)

    async def register(self, urls: list[URL]) -> None:
        """Register ``urls`` in place of those registered: the new ones first, so that no service is ever missing."""
        # One interface registration describes every protocol on the same port, also in Nacos.
        urls = [url for url in urls if not url.get_parameter(IS_EXTRA_KEY, boolean, False)]
        with check_center(self.registry):
            if self.client is None:
                self.client = await get_interface_registry(self.registry)
            for url in urls:
                if url not in self.registered:
                    self.registered[url] = await self.kept.keep(self.client.register(url))
        for url in [url for url in self.registered if url not in urls]:
            await self.registered.pop(url)()

    async def unregister(self) -> None:
        while self.registered:
            await self.registered.pop(next(iter(self.registered)))()


@attrs.define(kw_only=True, eq=False)
class _InstanceRegistration:
    """The instance of the application registered with a registry that registers instances."""

    registry: URL
    client: InstanceRegistry | None = None
    kept: KeptContexts
    report: MetadataReport | None = None
    metadata_type: MetadataType
    metadata: LocalMetadata
    consumer: str | None = None
    advertised_host: str | None = None
    mapping_retry_interval: float | None = None
    mapping_retry_at: float | None = None
    mapped: set[str] = attrs.field(factory=set)
    active: MetadataInfo | None = None
    copies: Latest[MetadataInfo] = attrs.field(factory=Latest)
    # What releases the instance registered.
    release: Callable[[], Awaitable[None]] | None = None
    # The registration time of the first instance, which every later one keeps.
    timestamp: str = attrs.field(factory=registration_time)
    revision: str | None = None

    @property
    def copy_in_background(self) -> bool:
        center = report_url(self.registry)
        return (
            self.metadata_type is MetadataType.LOCAL
            and center.get_parameter(REPORT_METADATA_KEY, boolean, False)
            and not center.get_parameter(SYNC_REPORT_KEY, boolean, False)
        )

    async def copy_reports(self) -> None:
        """Copy the latest local metadata, retrying failures until superseded."""
        async for info in self.copies:
            assert self.report is not None
            for delay in backoff():
                if self.active is not info:
                    break
                try:
                    await retry_report(self.registry, partial(self.report.publish_app_metadata, info))
                except Exception:
                    _logger.warning("Cannot copy local metadata for %s, retrying", info.app, exc_info=True)
                    await anyio.sleep(delay)
                else:
                    break

    async def repeat_report(self, period: float) -> None:
        """Repair missing mappings and the current revision without replacing the registered instance."""
        while True:
            await anyio.sleep(period)
            info = self.active
            if info is None or self.report is None:
                continue
            try:
                if self.metadata_type is MetadataType.REMOTE or report_url(self.registry).get_parameter(
                    REPORT_METADATA_KEY, boolean, False
                ):
                    await retry_report(self.registry, partial(self.report.publish_app_metadata, info))
                for interface in sorted(self.mapped):
                    await retry_report(
                        self.registry, partial(self.report.register_service_app_mapping, interface, info.app)
                    )
            except Exception:
                _logger.warning("Cannot refresh metadata for %s, retrying next period", info.app, exc_info=True)

    async def register(self, urls: list[URL]) -> None:
        """Register the instance that serves ``urls``, replacing the one registered when its metadata changes."""
        # Registries hold URLs of this application only, which DubboConfig gives a name.
        app = self.consumer or urls[0].parameters[APPLICATION_KEY]
        info = MetadataInfo.from_services(app, [_service_info(url) for url in urls])
        if info.revision == self.revision:
            return
        if self.mapping_retry_at is not None:
            remaining = self.mapping_retry_at - anyio.current_time()
            if remaining > 0:
                waiting = Deferred(f"Waiting to retry the application mapping for {app}")
                waiting.retry_after = remaining
                raise waiting
            self.mapping_retry_at = None

        # Local listeners are part of the running application even when a center starts later.
        metadata_service = metadata_version = None
        if self.metadata_type is MetadataType.LOCAL:
            metadata_service = _metadata_service_parameters(await self.metadata.serve(info))
            metadata_version = self.metadata.version

        with check_center(self.registry):
            if self.client is None:
                self.client = await get_instance_registry(self.registry)
        if self.consumer:
            # An empty revision has no callable providers or interface mappings.
            listener = self.metadata.urls[0]
            host = await registered_host(self.advertised_host or listener.host, [self.registry])
            values = instance_metadata(info, self.metadata_type, [], metadata_service, metadata_version)
            values[TIMESTAMP_KEY] = self.timestamp
            instance = ServiceInstance(app=app, host=host, port=_advertised_port(listener), metadata=values)
            with check_center(self.registry):
                self.release = await self.kept.keep(self.client.register(instance))
            self.revision = info.revision
            return

        if self.report is None:
            self.report = await retry_report(self.registry, partial(get_metadata_report, self.registry))

        copy_local = report_url(self.registry).get_parameter(REPORT_METADATA_KEY, boolean, False)
        if self.metadata_type is MetadataType.REMOTE or (copy_local and not self.copy_in_background):
            await retry_report(self.registry, partial(self.report.publish_app_metadata, info))
        values = instance_metadata(info, self.metadata_type, urls, metadata_service, metadata_version) | {
            TIMESTAMP_KEY: self.timestamp
        }

        first = urls[0]
        assert first.host is not None
        assert first.port is not None
        interfaces = {url.parameters.get(INTERFACE_KEY, url.path) for url in urls}
        for interface in sorted(interfaces - self.mapped):
            try:
                await retry_report(self.registry, partial(self.report.register_service_app_mapping, interface, app))
            except Deferred as error:
                if self.mapping_retry_interval is not None:
                    self.mapping_retry_at = anyio.current_time() + self.mapping_retry_interval
                    error.retry_after = self.mapping_retry_interval
                raise
            self.mapped.add(interface)
        instance = ServiceInstance(app=app, host=first.host, port=first.port, metadata=values)
        # The new instance replaces the one before, which then leaves it on exiting.
        with check_center(self.registry):
            release, replaced = await self.kept.keep(self.client.register(instance)), self.release
        self.release, self.revision = release, info.revision
        self.active = info
        if self.copy_in_background:
            self.copies.publish(info)
        if replaced is not None:
            await replaced()

    async def unregister(self) -> None:
        release, self.release = self.release, None
        if release is not None:
            await release()


def _advertised_port(url: URL) -> int:
    """Return the port to register for the server of ``url``: the one the configuration sets, else the one bound."""
    port = cast(int | None, url.attributes.get(ADVERTISED_PORT)) or url.port
    assert port is not None
    return port


def _metadata_service_parameters(url: URL) -> dict[str, str]:
    """Return the URL parameters that the instance metadata publishes for the MetadataService served with ``url``."""
    return {
        VERSION_KEY: url.parameters[VERSION_KEY],
        DUBBO_VERSION_KEY: DUBBO_VERSION,
        RELEASE_KEY: RELEASE,
        SIDE_KEY: "provider",
        "port": str(_advertised_port(url)),
        "protocol": url.protocol,
    }


def _service_info(url: URL) -> ServiceInfo:
    assert url.port is not None
    return ServiceInfo(
        name=url.parameters.get(INTERFACE_KEY, url.path),
        group=url.parameters.get(GROUP_KEY),
        version=url.parameters.get(VERSION_KEY),
        protocol=url.protocol,
        port=url.port,
        path=url.path,
        # The registration time would give every start a new revision.
        params={key: value for key, value in url.parameters.items() if key != TIMESTAMP_KEY},
    )
