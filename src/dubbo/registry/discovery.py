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

"""How a reference finds the provider URLs a registry holds: registered by interface, or through instances."""

import logging
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Collection, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Self, cast

import anyio
import attrs
from anyio.abc import TaskGroup, TaskStatus

from dubbo.constants import INTERFACE_KEY
from dubbo.exceptions import DubboError
from dubbo.extension import Resource
from dubbo.metadata import MetadataInfo, MetadataReport, get_metadata_report
from dubbo.metadata.instance import InstanceMetadata, read_metadata
from dubbo.url import APPLICATION_SCOPE, METADATA_CONSUMER_URL, URL
from dubbo.utils import Latest, SharedWatches, backoff, create_background_task_group, follow

from .base import InstanceRegistry, ServiceInstance, get_instance_registry, get_interface_registry

__all__ = ["subscribe_by_instance", "subscribe_by_interface"]

_logger = logging.getLogger(__name__)

# The URLs of the services of an application, by service path.
_Services = Mapping[str, list[URL]]
# Seconds a metadata read goes unanswered before the next instance of its revision is read beside it.
_READ_STAGGER = 0.25
# Seconds the services of an application wait for the metadata of a revision that does not answer.
_READ_WAIT = 1.0


@asynccontextmanager
async def subscribe_by_interface(
    registry: URL, interface: str, *, group: str | None, version: str | None
) -> AsyncGenerator[AsyncIterator[list[URL]]]:
    """Watch the provider URLs of ``interface`` registered by interface in ``registry`` until the context exits.

    The arguments and the iterator follow the contract of ``InterfaceRegistry.subscribe``.
    """
    implementation = await get_interface_registry(registry)
    async with implementation.subscribe(interface, group=group, version=version) as snapshots:
        yield snapshots


@asynccontextmanager
async def subscribe_by_instance(
    registry: URL, interface: str, apps: Collection[str] | None
) -> AsyncGenerator[AsyncIterator[list[URL]]]:
    """Watch the provider URLs of ``interface`` until the context exits, from the instances ``registry`` holds.

    The instances are those of ``apps``, else of the applications mapped to
    ``interface``. The references of the application of ``registry`` share
    one watch of each mapping and each application.
    """
    instances = await get_instance_registry(registry)
    report = await get_metadata_report(registry)
    consumer = cast(URL | None, registry.attributes.get(METADATA_CONSUMER_URL)) or URL(
        protocol="consumer", attributes={APPLICATION_SCOPE: registry.scope}
    )
    resolver = await registry.scope.share(
        (_InstanceResolver, registry), lambda: _InstanceResolver(instances, report, consumer)
    )
    async with resolver.subscribe(interface, apps) as snapshots:
        yield snapshots


class _InstanceResolver(Resource):
    """Finds the providers of interfaces in one registry through the instances of the applications that provide them.

    The metadata report maps an interface to the applications that provide
    it. Each instance of an application registers the revision of its
    metadata, which lists the services of the application, and that
    metadata with the address of the instance gives the URLs of its
    services. The subscriptions share one watch of each mapping and each
    application, which runs while some subscription follows it, so an
    application is watched, and the metadata of each revision read, once
    however many of its services are referenced.
    """

    def __init__(self, registry: InstanceRegistry, report: MetadataReport, consumer: URL) -> None:
        """The MetadataService of instances is called with the parameters and the attributes of ``consumer``."""
        self._registry = registry
        self._report = report
        self._consumer = consumer
        self._stack = AsyncExitStack()
        self._mappings: SharedWatches[str, frozenset[str]] | None = None
        self._apps: SharedWatches[str, _Services] | None = None

    @asynccontextmanager
    async def subscribe(self, interface: str, apps: Collection[str] | None) -> AsyncGenerator[AsyncIterator[list[URL]]]:
        """Watch the provider URLs of ``interface`` until the context exits, in ``apps``, else in those mapped to it.

        The iterator yields the current URLs first, then the URLs after each
        change. The first URLs come once the mapping is read, which may fail,
        and every application has been watched once. An application whose
        watch fails has no URLs and is watched again after a delay. After the
        first URLs, the iterator neither raises nor ends until the context
        exits.
        """
        if self._mappings is None or self._apps is None:
            raise RuntimeError("the resolver is closed")

        async with create_background_task_group() as task_group:
            watch = _InterfaceWatch(interface, self._apps, task_group)
            if apps is not None:
                await watch.follow_apps(apps)
            else:
                await task_group.start(watch.follow_mapping, self._mappings)
            try:
                yield aiter(watch.latest)
            finally:
                task_group.cancel_scope.cancel()

    async def aclose(self) -> None:
        self._mappings = self._apps = None
        await self._stack.aclose()

    async def __aenter__(self) -> Self:
        async with AsyncExitStack() as stack:
            task_group = await stack.enter_async_context(anyio.create_task_group())
            stack.callback(task_group.cancel_scope.cancel)
            self._mappings = SharedWatches(task_group, self._watch_mapping)
            self._apps = SharedWatches(task_group, self._watch_app)
            self._stack = stack.pop_all()

        return self

    async def _watch_mapping(self, interface: str, latest: Latest[frozenset[str]]) -> None:
        async with self._report.subscribe_service_app_mapping(interface) as mappings:
            async for apps in mappings:
                latest.publish(apps)

    async def _watch_app(self, app: str, latest: Latest[_Services]) -> None:
        async with self._registry.subscribe(app) as snapshots, anyio.create_task_group() as task_group:
            metadata = _AppMetadata(
                app=app, report=self._report, consumer=self._consumer, task_group=task_group, publish=latest.publish
            )
            async for instances in snapshots:
                await metadata.follow(instances)
            task_group.cancel_scope.cancel()


class _InterfaceWatch:
    """The provider URLs of one interface across the applications that provide it."""

    def __init__(self, interface: str, apps: SharedWatches[str, _Services], task_group: TaskGroup) -> None:
        self.latest: Latest[list[URL]] = Latest()
        self._interface = interface
        self._apps = apps
        self._task_group = task_group
        self._urls: dict[str, list[URL]] = {}
        self._scopes: dict[str, anyio.CancelScope] = {}
        self._started = False

    async def follow_mapping(
        self, mappings: SharedWatches[str, frozenset[str]], *, task_status: TaskStatus[None]
    ) -> None:
        """Follow the applications the mapping names; the first names fail the subscription if they cannot be read."""
        await follow(
            lambda: mappings.follow(self._interface),
            self.follow_apps,
            f"the applications that provide {self._interface}",
            task_status=task_status,
        )

    async def follow_apps(self, apps: Collection[str]) -> None:
        """Follow ``apps`` from now on, returning once each new one has been watched once."""
        for app in self._scopes.keys() - set(apps):
            self._scopes.pop(app).cancel()
            self._urls.pop(app, None)

        added = sorted(set(apps) - self._scopes.keys())
        for app in added:
            self._scopes[app] = anyio.CancelScope()
        async with anyio.create_task_group() as starting:
            for app in added:
                starting.start_soon(self._task_group.start, self._follow_app, app, self._scopes[app])

        self._started = True
        self._publish()

    async def _follow_app(self, app: str, scope: anyio.CancelScope, *, task_status: TaskStatus[None]) -> None:
        async def receive(services: _Services) -> None:
            # A follower replaced after its application left and came back publishes nothing.
            if self._scopes.get(app) is scope:
                self._urls[app] = services.get(self._interface, [])
                self._publish()

        with scope:
            await follow(
                lambda: self._apps.follow(app),
                receive,
                f"the instances of {app}",
                retry_first=True,
                task_status=task_status,
            )

    def _publish(self) -> None:
        if self._started:
            self.latest.publish([url for app in sorted(self._urls) for url in self._urls[app]])


@attrs.define(frozen=True, kw_only=True, eq=False)
class _Resolved:
    """The URLs found for an instance, and the instance metadata and the MetadataInfo they were made from."""

    metadata: InstanceMetadata
    info: MetadataInfo
    urls: list[URL]


@attrs.define(kw_only=True, eq=False)
class _Reading:
    """The reading of one revision that is not read yet.

    Attributes:
        instances: The instances to read it from, as last seen.
        scope: Cancelled once no instance has the revision.
        tried: Set once every instance was read once in vain, or one answered.
    """

    instances: list[InstanceMetadata]
    scope: anyio.CancelScope = attrs.field(factory=anyio.CancelScope)
    tried: anyio.Event = attrs.field(factory=anyio.Event)


@attrs.define(kw_only=True, eq=False)
class _AppMetadata:
    """Turns the instances of one application into the URLs of its services, reading its metadata once per revision.

    A revision is read in ``task_group``, again after a delay while it
    cannot be read, until it is or no instance has it. The services are
    published once each new revision was tried, at most `_READ_WAIT` seconds
    after the instances came, and again as each revision left is read.

    Attributes:
        app: The application.
        report: Where remote metadata is read from.
        consumer: What the MetadataService of its instances is called with.
        task_group: Runs the reading of each revision.
        publish: Takes the URLs of the services, by interface.
        infos: The metadata of the revisions in use that were read.
        resolved: What was last found for each instance, by id.
    """

    app: str
    report: MetadataReport
    consumer: URL
    task_group: TaskGroup
    publish: Callable[[_Services], None]
    infos: dict[str, MetadataInfo] = attrs.field(factory=dict)
    resolved: dict[str, _Resolved] = attrs.field(factory=dict)
    # The instances as last followed, by id.
    _found: dict[str, InstanceMetadata] = attrs.field(factory=dict, init=False)
    # The reading under way of each revision in use that is not read yet.
    _reading: dict[str, _Reading] = attrs.field(factory=dict, init=False)
    # Whether `follow` is about to publish, so that a revision read meanwhile leaves publishing to it.
    _settling: bool = attrs.field(default=False, init=False)

    async def follow(self, instances: list[ServiceInstance]) -> None:
        """Publish the services of ``instances``, once the revisions new with them were tried or `_READ_WAIT` seconds passed."""
        # 1. The instances that say where their metadata is, by id.
        found: dict[str, InstanceMetadata] = {}
        for instance in instances:
            try:
                metadata = InstanceMetadata.from_metadata(instance.host, instance.port, instance.metadata)
            except ValueError:
                _logger.warning("Ignoring an instance of %s", self.app, exc_info=True)
                continue
            if metadata is not None:
                found[instance.id] = metadata
        self._found = found

        # 2. Forget the revisions no instance has, and read those that are new.
        by_revision: dict[str, list[InstanceMetadata]] = {}
        for metadata in found.values():
            by_revision.setdefault(metadata.revision, []).append(metadata)
        self.infos = {revision: info for revision, info in self.infos.items() if revision in by_revision}
        for revision in self._reading.keys() - by_revision.keys():
            self._reading.pop(revision).scope.cancel()
        for revision, members in by_revision.items():
            reading = self._reading.get(revision)
            if reading is not None:
                reading.instances = members
            elif revision not in self.infos:
                reading = self._reading[revision] = _Reading(instances=members)
                self.task_group.start_soon(self._keep_reading, revision, reading)

        # 3. Publish once each was tried; one that does not answer is waited for no longer than the bound.
        self._settling = True
        try:
            with anyio.move_on_after(_READ_WAIT):
                for reading in tuple(self._reading.values()):
                    await reading.tried.wait()
        finally:
            self._settling = False
        self.publish(self._services())

    def _services(self) -> _Services:
        """Return the URLs of the services by interface, from the metadata read so far.

        An instance whose revision is not read yet keeps the URLs it had,
        and one whose metadata and revision do not change keeps the same URLs.
        """
        resolved: dict[str, _Resolved] = {}
        for instance_id, metadata in self._found.items():
            info = self.infos.get(metadata.revision)
            kept = self.resolved.get(instance_id)
            if info is None:
                if kept is not None:
                    resolved[instance_id] = kept
            elif kept is not None and kept.metadata == metadata and kept.info is info:
                resolved[instance_id] = kept
            else:
                resolved[instance_id] = _Resolved(metadata=metadata, info=info, urls=self._service_urls(metadata, info))
        self.resolved = resolved

        # The services by their interfaces, which a reference subscribes to; their paths may differ.
        services: dict[str, list[URL]] = {}
        for each in resolved.values():
            for url in each.urls:
                services.setdefault(url.parameters.get(INTERFACE_KEY) or url.path, []).append(url)

        return services

    async def _keep_reading(self, revision: str, reading: _Reading) -> None:
        """Read ``revision`` until it is read, waiting a growing delay after each round of its instances in vain."""
        with reading.scope:
            delays = backoff()
            while True:
                await self._read(revision, reading.instances)
                reading.tried.set()
                if revision in self.infos:
                    break
                await anyio.sleep(next(delays))

            del self._reading[revision]
            if not self._settling:
                self.publish(self._services())

    async def _read(self, revision: str, instances: list[InstanceMetadata]) -> None:
        """Read the metadata of ``revision`` from the first of ``instances`` to answer.

        Each instance is read once the one before fails, or after `_READ_STAGGER`
        seconds without an answer; the first answer ends the others.
        """
        async with anyio.create_task_group() as task_group:

            async def read(instance: InstanceMetadata, failed: anyio.Event) -> None:
                try:
                    info = await read_metadata(self.app, instance, self.report, self.consumer)
                except (DubboError, OSError, ValueError):
                    _logger.warning(
                        "Cannot read the metadata of %s:%d at revision %s; trying another instance",
                        instance.host,
                        instance.port,
                        revision,
                        exc_info=True,
                    )
                    info = None
                if info is not None and info.services:
                    self.infos[revision] = info
                    task_group.cancel_scope.cancel()
                failed.set()

            for instance in instances:
                failed = anyio.Event()
                task_group.start_soon(read, instance, failed)
                with anyio.move_on_after(_READ_STAGGER):
                    await failed.wait()

    def _service_urls(self, metadata: InstanceMetadata, info: MetadataInfo) -> list[URL]:
        try:
            return metadata.service_urls(info)
        except ValueError:
            # Kept as no URLs, so that the other instances still have theirs and this one is logged once.
            _logger.warning(
                "Ignoring the instance %s:%d of %s, whose metadata at revision %s holds no valid URL",
                metadata.host,
                metadata.port,
                self.app,
                metadata.revision,
                exc_info=True,
            )
            return []
