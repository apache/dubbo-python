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

"""How a reference calls its providers: those it names, and those its registries hold."""

from collections.abc import AsyncGenerator, AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, aclosing, asynccontextmanager
from functools import partial

from dubbo.cluster import DynamicDirectory, StaticDirectory, create_cluster, create_routers
from dubbo.cluster.router.media import MediaRouter
from dubbo.constants import (
    APPLICATION_KEY,
    CLUSTER_KEY,
    DEFAULT_ROUTERS,
    GROUP_KEY,
    INTERFACE_KEY,
    LOCAL_PROTOCOL,
    MESH_ENABLE_KEY,
    PREFERRED_KEY,
    PROTOCOL_KEY,
    PROVIDED_BY_KEY,
    REFERENCE_FILTER_KEY,
    REGISTRY_PREFERRED_KEY,
    REGISTRY_ZONE_KEY,
    ROUTER_KEY,
    THREADS_KEY,
    UNLOAD_CLUSTER_RELATED_KEY,
    VERSION_KEY,
    WEIGHT_KEY,
    ZONE_AWARE_CLUSTER,
    ZONE_KEY,
)
from dubbo.extension import ApplicationScope
from dubbo.filter import chain_filters, create_attempt_filters, create_filters
from dubbo.filter.callback import CallbackFilter
from dubbo.filter.capacity import CapacityFilter
from dubbo.filter.policy import PolicyFilter
from dubbo.filter.telemetry import observe
from dubbo.protocol import get_protocol
from dubbo.protocol.listener import listen_to_provider
from dubbo.protocol.local import LocalInvoker
from dubbo.rpc.definition import Service
from dubbo.rpc.invocation import Invoker
from dubbo.url import METHOD_CALLBACKS, METHOD_POLICIES, URL
from dubbo.utils import Latest, create_background_task_group
from dubbo.utils.cache import Snapshot
from dubbo.utils.converters import boolean, comma_separated

from .base import RegistryMode, registry_mode
from .consumer import Consumer, register_consumer
from .discovery import subscribe_by_instance, subscribe_by_interface
from .registration import registered_host
from .retry import deferred, report_url
from .snapshots import cached

__all__ = ["refer"]


@asynccontextmanager
async def refer(
    url: URL,
    definition: Service,
    providers: Sequence[URL],
    registries: Sequence[URL],
    *,
    generic: str | None,
    directories: list[DynamicDirectory] | None = None,
) -> AsyncGenerator[Invoker]:
    """Yield the invoker of the reference ``url`` until the context exits, registered as a consumer meanwhile.

    It calls ``providers``, the providers ``url`` names directly, with URLs
    `dubbo.registry.consumer.Consumer.direct` makes, and the providers
    ``registries`` hold, connecting to each in the background.
    The parameters of ``url`` say how: the cluster each set of providers is
    called through, ``cluster``, the applications that provide the
    service, ``provided-by``, the routers that narrow the providers of each
    call, ``router``, the filters each call goes through once, whatever the
    retries, ``reference.filter``, and the settings each attempt on a
    provider takes its filters from, such as ``actives`` and
    ``reference.attempt-filter``. Without registries, ``providers`` are one
    set. Otherwise each registry gives one invoker, and each of
    ``providers`` is one besides; with several, the ``zone-aware`` cluster
    chooses among them by the ``preferred``, ``zone`` and ``weight`` of
    each registry.

    The reference calls from its host, else the local address that reaches
    ``registries``, and is registered as a consumer as
    `dubbo.registry.consumer.register_consumer` describes.
    If supplied, ``directories`` collects the registry directories for the startup check.

    Raises:
        RuntimeError: ``url`` or a registry belongs to no running application.
        ValueError: A parameter of ``url`` or of a registry is invalid.
        ZookeeperError: A ZooKeeper registry cannot be reached.
    """
    if url.protocol == LOCAL_PROTOCOL:
        invoker = await _observe(LocalInvoker(url))
    else:
        url = url.replace(host=await registered_host(url.host, registries))
        invoker = await _create_invoker(url, definition, providers, registries, directories)
    async with aclosing(invoker), register_consumer(url, definition, registries, generic=generic):
        filters = create_filters(url.get_parameter(REFERENCE_FILTER_KEY, comma_separated, ()), url)
        if METHOD_POLICIES in url.attributes:
            filters.insert(0, PolicyFilter(url, consumer=True))
        if THREADS_KEY in url.parameters:
            filters.insert(0, CapacityFilter(url, consumer=True))
        if METHOD_CALLBACKS in url.attributes:
            filters.insert(0, CallbackFilter(url))
        yield chain_filters(invoker, observe(filters, url, "client"))


async def _create_invoker(
    url: URL,
    definition: Service,
    providers: Sequence[URL],
    registries: Sequence[URL],
    directories: list[DynamicDirectory] | None,
) -> Invoker:
    """Return the invoker of the providers of the reference ``url``, which the caller closes, as `refer` describes."""
    scope = url.scope
    bypass = url.get_parameter(MESH_ENABLE_KEY, boolean, False) and url.get_parameter(
        UNLOAD_CLUSTER_RELATED_KEY, boolean, False
    )
    if bypass and (registries or len(providers) != 1):
        raise ValueError("mesh cluster bypass requires one direct provider")
    routers = (
        []
        if registries or bypass
        else create_routers(url.get_parameter(ROUTER_KEY, comma_separated, DEFAULT_ROUTERS), url)
    )
    consumer = Consumer(
        interface=url.path,
        group=url.parameters.get(GROUP_KEY),
        version=url.parameters.get(VERSION_KEY),
        parameters=url.parameters,
        attributes=url.attributes,
        java_interface=definition.java_interface,
    )
    invokers = []
    async with AsyncExitStack() as stack:
        for registry in registries:
            # The parameters that choose among registries are not those of the calls.
            invoker = await _refer_registry(
                registry, consumer, definition, url.update_parameters(_choice(registry)), directories
            )
            stack.push_async_callback(invoker.aclose)
            invokers.append(invoker)
        for provider in providers:
            # A direct URL already names the desired protocol. A restriction
            # on the reference may select another advertised on the same port.
            selected = provider if consumer.accepts_protocol(provider.protocol) else consumer.select_protocol(provider)
            if selected is None:
                continue
            invoker = await _refer_provider(consumer.direct(selected), definition, scope)
            stack.push_async_callback(invoker.aclose)
            invokers.append(invoker)
        # The caller, or the cluster over them, owns them from here.
        stack.pop_all()

    if not registries:
        if providers and not invokers:
            raise ValueError(f"no direct URL matches protocol {url.parameters[PROTOCOL_KEY]!r}")
        if bypass:
            return invokers[0]
        return await create_cluster(url, StaticDirectory(invokers, [*routers, MediaRouter(url, direct=True)]))
    if len(invokers) == 1:
        return invokers[0]
    # As in Java ReferenceConfig, the last registry selects the outer cluster.
    # Each directory keeps the reference's policy for its own providers.
    policy = registries[-1].parameters.get(CLUSTER_KEY, ZONE_AWARE_CLUSTER)
    return await create_cluster(
        url.update_parameters({CLUSTER_KEY: policy}),
        StaticDirectory(invokers, [MediaRouter(url, direct=True, nested=True)]),
    )


def _choice(registry: URL) -> dict[str, str]:
    """Return the parameters that choose among the invokers of several registries, from those of ``registry``.

    Raises:
        ValueError: ``preferred`` is not a boolean.
    """
    parameters = registry.parameters
    choice = {}
    if registry.get_parameter(PREFERRED_KEY, boolean, False):
        choice[REGISTRY_PREFERRED_KEY] = "true"
    if parameters.get(ZONE_KEY):
        choice[REGISTRY_ZONE_KEY] = parameters[ZONE_KEY]
    if WEIGHT_KEY in parameters:
        choice[WEIGHT_KEY] = parameters[WEIGHT_KEY]

    return choice


async def _refer_registry(
    registry: URL,
    consumer: Consumer,
    definition: Service,
    url: URL,
    directories: list[DynamicDirectory] | None = None,
) -> Invoker:
    """Return the invoker of the providers of ``consumer`` that ``registry`` holds, found as its mode says.

    In mode ``all``, the ``zone-aware`` cluster calls those found by
    instance while there are any, else those found by interface. The caller
    closes the invoker.
    """
    mode = registry_mode(registry)
    interface = url.path
    apps = url.get_parameter(PROVIDED_BY_KEY, comma_separated, None)
    routers = url.get_parameter(ROUTER_KEY, comma_separated, DEFAULT_ROUTERS)
    refer = partial(_refer_provider, definition=definition, scope=registry.scope)

    def watch(
        kind: str, subscribe: Callable[[str], AbstractAsyncContextManager[AsyncIterator[list[URL]]]], target: URL
    ) -> AbstractAsyncContextManager[AsyncIterator[list[URL]]]:
        snapshot = Snapshot.for_center(
            registry,
            kind,
            url.parameters.get(APPLICATION_KEY),
            interface,
            consumer.java_interface,
            consumer.group,
            consumer.version,
            url.parameters.get(PROTOCOL_KEY),
            apps,
            report_url(registry).render_as_string(hide_secrets=False),
        )
        source = partial(_subscribe, consumer, subscribe)
        return consumer.watch(cached(snapshot, source) if snapshot else source(), target)

    name = f"{interface} in {registry.protocol}://{registry.address}"
    clusters: list[Invoker] = []
    async with AsyncExitStack() as stack:
        if mode is not RegistryMode.INTERFACE:
            # In mode all, these are called while there are any; alone, the cluster is the registry's as it is
            # configured, which the zone-aware choice among registries reads.
            preferred = url.update_parameters({REGISTRY_PREFERRED_KEY: "true"}) if mode is RegistryMode.ALL else url
            directory = DynamicDirectory(
                lambda: watch("instance", partial(subscribe_by_instance, registry, apps=apps), preferred),
                refer,
                name,
                [*create_routers(routers, preferred), MediaRouter(preferred)],
                retry_first=deferred,
            )
            clusters.append(await create_cluster(preferred, directory))
            stack.push_async_callback(clusters[-1].aclose)
            if directories is not None:
                directories.append(directory)
        if mode is not RegistryMode.INSTANCE:
            directory = DynamicDirectory(
                lambda: watch(
                    "interface",
                    partial(subscribe_by_interface, registry, group=consumer.group, version=consumer.version),
                    url,
                ),
                refer,
                name,
                [*create_routers(routers, url), MediaRouter(url)],
                retry_first=deferred,
            )
            clusters.append(await create_cluster(url, directory))
            stack.push_async_callback(clusters[-1].aclose)
            if directories is not None:
                directories.append(directory)
        # The caller, or the zone-aware cluster, owns them from here.
        stack.pop_all()

    if len(clusters) == 1:
        return clusters[0]
    return await create_cluster(
        url.update_parameters({CLUSTER_KEY: ZONE_AWARE_CLUSTER}),
        StaticDirectory(clusters, [MediaRouter(url, nested=True)]),
    )


@asynccontextmanager
async def _subscribe(
    consumer: Consumer, subscribe: Callable[[str], AbstractAsyncContextManager[AsyncIterator[list[URL]]]]
) -> AsyncGenerator[AsyncIterator[list[URL]]]:
    """Watch both service names in one directory, where one address gets one weight."""
    alias = consumer.java_interface
    if not alias or alias == consumer.interface or not consumer.accepts_protocol("tri"):
        async with subscribe(consumer.interface) as snapshots:
            yield snapshots
        return

    latest: Latest[list[URL]] = Latest()
    providers: dict[str, list[URL]] = {}
    names = (consumer.interface, alias)

    def endpoint(url: URL) -> tuple[str | None, int | None, str | None, str | None]:
        return url.host, url.port, url.parameters.get(GROUP_KEY), url.parameters.get(VERSION_KEY)

    async def receive(name: str, snapshots: AsyncIterator[list[URL]]) -> None:
        try:
            async for urls in snapshots:
                providers[name] = urls
                if len(providers) == 2:
                    primary, alternate = (providers[key] for key in names)
                    # The same Triple endpoint may advertise both paths. Prefer the protobuf path.
                    seen = {
                        endpoint(url)
                        for url in primary
                        if url.protocol == "tri" and url.parameters.get(INTERFACE_KEY, url.path) == consumer.interface
                    }
                    latest.publish(
                        primary
                        + [
                            url
                            for url in alternate
                            if url.protocol != "tri"
                            or url.parameters.get(INTERFACE_KEY, url.path) != alias
                            or endpoint(url) not in seen
                        ]
                    )
        except Exception as error:
            latest.close(error)
        else:
            latest.close()

    async with (
        subscribe(consumer.interface) as original,
        subscribe(alias) as java,
        create_background_task_group() as tasks,
    ):
        tasks.start_soon(receive, consumer.interface, original)
        tasks.start_soon(receive, alias, java)
        try:
            yield aiter(latest)
        finally:
            tasks.cancel_scope.cancel()


async def _refer_provider(provider: URL, definition: Service, scope: ApplicationScope) -> Invoker:
    """Return the invoker of ``provider``, each attempt on it through the filters its settings add; the caller closes it."""
    protocol = await get_protocol(provider.protocol, scope)
    return await _observe(await protocol.refer(provider, definition))


async def _observe(invoker: Invoker) -> Invoker:
    try:
        return await listen_to_provider(
            chain_filters(invoker, observe(create_attempt_filters(invoker.url), invoker.url, "attempt"))
        )
    except BaseException:
        await invoker.aclose()
        raise
