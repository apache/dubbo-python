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

"""The Dubbo application: its configuration, and the order it starts and stops in."""

import asyncio
import contextlib
import logging
import signal
from collections.abc import AsyncGenerator, Callable, Generator, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from functools import partial
from os import PathLike
from typing import Self, TypeVar, cast

import anyio
import attrs

from dubbo.cluster import DynamicDirectory
from dubbo.config import (
    ApplicationConfig,
    ConfigCenterConfig,
    ConfigError,
    ConsumerConfig,
    DubboConfig,
    MetadataReportConfig,
    MetricsConfig,
    ProtocolConfig,
    ProviderConfig,
    ReferenceConfig,
    RegistryConfig,
    ServiceConfig,
    ShutdownConfig,
    TLSConfig,
    TracingConfig,
)
from dubbo.config.data import merge
from dubbo.config.loading import ConfigSource, load_config
from dubbo.config.structure import unstructure_config
from dubbo.config.urls import (
    direct_urls,
    reference_registries,
    reference_url,
    service_registries,
    service_urls,
)
from dubbo.constants import CHECK_KEY, DEFAULT_CHECK, DEFAULT_GENERIC, DEFAULT_SHUTWAIT, LOCAL_PROTOCOL, PROTOCOL_KEY
from dubbo.exceptions import RpcError, Status
from dubbo.extension import ApplicationScope, ExtensionError, extensions
from dubbo.filter.telemetry import Metric, Span, Telemetry
from dubbo.protocol import get_protocol
from dubbo.protocol.exported import export_services
from dubbo.registry.provider import register_services
from dubbo.registry.reference import refer
from dubbo.rpc.client import GenericService, proxy
from dubbo.rpc.definition import Service, get_definition
from dubbo.rpc.invocation import Invocation, Invoker, Result
from dubbo.transport.tls import CertificateProvider
from dubbo.url import URL
from dubbo.utils.async_ import map_limited
from dubbo.utils.converters import boolean

__all__ = ["Dubbo"]

T = TypeVar("T")

# Seconds a reference that checks waits at startup for a provider, as for one its own application registers.
_CHECK_GRACE = 3.0
_CHECK_INTERVAL = 0.05
# The signals that stop an application that serves forever.
_SIGNALS = (signal.SIGINT, signal.SIGTERM)

_logger = logging.getLogger(__name__)


class Dubbo(anyio.AsyncContextManagerMixin):
    """A Dubbo application: the services it exports, the references it calls, and their configuration.

    The application runs while ``async with`` holds it: entering starts it,
    and leaving stops it, in the same task::

        app = Dubbo("dubbo.yaml")
        orders = app.refer(OrderService)
        app.export(UserServiceImpl(orders))

        async with app:
            await app.serve_forever()

    Configuration merges from low to high priority: ``sources`` in order,
    each a mapping or a file read by the parser of its suffix (``.properties``
    needs ``apache-dubbo[properties]``); the configuration center; environment
    variables named with ``env_prefix``, such as
    ``DUBBO__PROTOCOLS__TRI__PORT=50052``, ``__`` separating keys and JSON
    giving a mapping or a list; then the keyword arguments, and the
    ``config`` of `export` and `refer` and the ``url`` of `refer`. Mappings merge key by key; fields left as ``None`` keep the
    values of lower layers. The configuration center is the one the other
    layers set as ``config_center``, else the first registry that can serve
    as one; it cannot set itself. ``env_prefix=None`` ignores the
    environment; an empty one is refused. Nothing is read before the application starts.

    Starting prepares each reference to call the providers its ``urls``
    name and those its registries hold, connecting to each in the
    background; enters ``lifespan``; serves each exported service on its
    protocols, ``tri`` on port 50051 when the configuration defines none,
    and registers it; then waits up to ``consumer.check_reference_timeout``
    seconds (3 by default) in all for the references
    that check to find a provider. A failure closes what has started and
    raises.

    Leaving ``async with`` stops in reverse: the services leave the
    registries, stop and wait for their running calls, which may still
    call the references, and then the references close, all within
    ``shutdown.grace`` seconds, 10 by default, after which what still runs
    is cancelled. Cancelling the task, or a second SIGINT or SIGTERM after
    the one that ended `serve_forever`, stops at once, cancelling the
    running calls. To run beside another framework, enter the application
    where that framework starts and stops in one task, such as an ASGI
    lifespan.

    ``lifespan`` takes the application and returns an async context manager
    holding what the services use, such as a database pool. It is entered
    once the references are ready and before the services serve, and
    exited once they have stopped serving, before the references close.
    While it enters, the references can call other applications, but not
    the services of this one.

    Raises:
        TypeError: A configuration source is neither a path nor a mapping.
        ValueError: ``env_prefix`` is empty.
    """

    def __init__(
        self,
        *sources: ConfigSource,
        application: ApplicationConfig | None = None,
        registries: Mapping[str, RegistryConfig] | None = None,
        protocols: Mapping[str, ProtocolConfig] | None = None,
        provider: ProviderConfig | None = None,
        providers: Mapping[str, ProviderConfig] | None = None,
        consumer: ConsumerConfig | None = None,
        config_center: ConfigCenterConfig | None = None,
        metadata_report: MetadataReportConfig | None = None,
        metrics: MetricsConfig | None = None,
        tracing: TracingConfig | None = None,
        metadata_reports: Mapping[str, MetadataReportConfig] | None = None,
        tls: TLSConfig | None = None,
        shutdown: ShutdownConfig | None = None,
        lifespan: Callable[[Self], AbstractAsyncContextManager[object]] | None = None,
        env_prefix: str | None = "DUBBO__",
    ) -> None:
        for source in sources:
            if not isinstance(source, (str, PathLike, Mapping)):
                raise TypeError(f"configuration source must be a path or a mapping, not {type(source).__name__}")
        # An empty prefix would read every variable of the environment as configuration.
        if env_prefix == "":
            raise ValueError("env_prefix must not be empty; None ignores the environment")

        self._sources = sources
        self._env_prefix = env_prefix
        sections = {
            "application": application,
            "registries": registries,
            "protocols": protocols,
            "provider": provider,
            "providers": providers,
            "consumer": consumer,
            "config_center": config_center,
            "metadata_report": metadata_report,
            "metrics": metrics,
            "tracing": tracing,
            "metadata_reports": metadata_reports,
            "tls": tls,
            "shutdown": shutdown,
        }
        self._code = cast(dict[str, object], unstructure_config(sections))
        self._lifespan = lifespan
        self._config: DubboConfig | None = None

        # The services, and the contracts of references, by the name each is exported or referred to with.
        self._services: dict[str, Service] = {}
        self._references: dict[str, Service] = {}
        # The interface of each reference, and the generic mode of each called generically.
        self._interfaces: dict[str, str] = {}
        self._generic: dict[str, str] = {}
        # The url each reference is given in code.
        self._urls: dict[str, str] = {}
        # The settings each reference is given in code by refer, and the services and references the keyword
        # arguments give settings, which export and refer cannot give again.
        self._configs: dict[str, ReferenceConfig] = {}
        self._configured_services = frozenset(provider.services if provider is not None else ())
        self._configured_references = frozenset(consumer.references if consumer is not None else ())
        # From the moment starting begins until stopping ends.
        self._running = False
        self._ready = False
        self._telemetry: Telemetry | None = None
        # Set while the application runs: what makes the calls of each reference.
        self._invokers: dict[str, Invoker] = {}
        # Set while the application runs: the URLs its services are served with.
        self._exported: tuple[URL, ...] | None = None
        # Whether serve_forever returned on a signal, so that another one while stopping stops at once.
        self._signalled = False

    @property
    def config(self) -> DubboConfig:
        """The merged configuration, available once the application has started.

        Raises:
            RuntimeError: The application has not started.
        """
        if self._config is None:
            raise RuntimeError("the configuration is available once the application has started")
        return self._config

    @property
    def ready(self) -> bool:
        """Whether startup checks have completed and the application has yet to start stopping."""
        return self._ready

    @property
    def running(self) -> bool:
        """Whether starting, serving or draining, including while readiness is false."""
        return self._running

    @property
    def metrics(self) -> tuple[Metric, ...]:
        """Return an immutable snapshot of this run's counters, empty when disabled."""
        return () if self._telemetry is None else self._telemetry.snapshot()

    @property
    def spans(self) -> tuple[Span, ...]:
        """Return recent sampled spans in completion order."""
        return () if self._telemetry is None else tuple(self._telemetry.spans)

    @property
    def dropped_spans(self) -> int:
        """Number of spans lost to exporter errors or queue saturation in this run."""
        return 0 if self._telemetry is None else self._telemetry.dropped

    def prometheus(self) -> str:
        """Return Prometheus text for an existing scrape endpoint, empty if disabled."""
        return self._telemetry.prometheus() if self._telemetry and self._telemetry.metrics.enabled else ""

    @property
    def exported_urls(self) -> tuple[URL, ...]:
        """The URLs the services are served with, in the order they were exported, while the application runs.

        Each URL has the port bound, so that a service served on port 0
        tells the port it got. They include the services of the framework,
        such as the MetadataService.

        Raises:
            RuntimeError: The application is not running.
        """
        if self._exported is None:
            raise RuntimeError("the exported URLs are known while the application runs")
        return self._exported

    def export(self, implementation: object, *, name: str | None = None, config: ServiceConfig | None = None) -> None:
        """Expose ``implementation`` once the application starts.

        ``implementation`` is an object implementing a service contract, or
        a `Service` whose methods all have handlers. The service takes its
        settings from the entry ``name`` of ``provider.services``, and from
        ``config`` over it, field by field. ``name`` is the interface of the
        service by default; services of one interface, such as two versions
        of it, are exported under names of their own.

        Raises:
            RuntimeError: The application has started.
            TypeError: ``implementation`` does not implement a valid service
                contract, or leaves a method unimplemented.
            ValueError: ``name`` is empty, or a service of that name is
                already exported, or the contract gives two methods the same
                name, or ``config`` is given for a service that the
                ``provider`` argument configures.
        """
        self._check_not_started("export")

        service = implementation if isinstance(implementation, Service) else Service.from_implementation(implementation)
        name = _name(name, service.interface)
        if name in self._services:
            raise ValueError(f"{name} is already exported; another name exports its interface again")
        if config is not None:
            if name in self._configured_services:
                raise ValueError(f"{name} is already configured in provider.services")
            merge(self._code, {"provider": {"services": {name: unstructure_config(config)}}})

        self._services[name] = service

    def refer(
        self,
        contract: Callable[..., T],
        *,
        name: str | None = None,
        url: str | None = None,
        config: ReferenceConfig | None = None,
    ) -> T:
        """Return an object of type ``contract`` that calls its service once the application starts.

        The reference takes its settings from the entry ``name`` of
        ``consumer.references``, and from ``config`` over it, field by field.
        ``name`` is the interface of the service by default; references to
        one interface, such as to two versions of it, are made under names
        of their own. ``url`` names the
        provider to call directly, as in ``tri://127.0.0.1:50051``, over the
        ``urls`` of that entry; it is the short form of ``config.urls``,
        which may name it too, but no other. Referring again under the same
        name returns another object calling the same service, and may repeat
        ``url`` and ``config``. Calling before the application has started, or after it
        has stopped, raises `RuntimeError`.

        Each method of the object has the name, signature, type annotations
        and docstring of the method of ``contract`` it calls, as `inspect`
        and `typing.get_type_hints` report them, so that it can be given
        where a function is described by them, such as a tool of an agent.

        Raises:
            RuntimeError: The application has started.
            TypeError: ``contract`` is not a valid service contract.
            ValueError: ``name`` is empty, or another contract or interface
                already refers under it, or another ``url`` or ``config``
                was given for it, or
                ``config`` is given for a service that the ``consumer``
                argument configures, or ``url`` is not what ``config.urls``
                names, or the contract gives two methods the same name.
        """
        self._check_not_started("refer")

        definition = get_definition(contract)
        name = _name(name, definition.interface)
        if self._references.get(name, definition) != definition:
            raise ValueError(f"another contract already refers to {name}")
        self._check_interface(name, definition.interface)
        # Made before anything is recorded, so that a contract it refuses leaves the application as it was.
        service = proxy(contract, partial(self._invoke, name))
        self._refer_settings(name, url, config)
        self._references[name] = definition
        self._interfaces[name] = definition.interface

        return service

    def refer_generic(
        self,
        interface: str,
        *,
        name: str | None = None,
        url: str | None = None,
        config: ReferenceConfig | None = None,
        generic: str = DEFAULT_GENERIC,
    ) -> GenericService:
        """Return a `GenericService` that calls the service ``interface`` by method name once the application starts.

        The reference takes its settings from the entry ``name`` of
        ``consumer.references``, which may configure any method, and from
        ``config`` over it; ``url`` names the provider to call directly. The three are
        taken as `refer` takes them. A contract may refer under the same
        name, sharing its settings and providers.
        ``generic`` names the form of the arguments and results, as
        `GenericService` lists them. Calling before the application has
        started, or after it has stopped, raises `RuntimeError`.

        Raises:
            RuntimeError: The application has started.
            ValueError: ``interface`` or ``name`` is empty, ``generic`` names
                no form, another interface, ``url``, ``config`` or
                ``generic`` was given under ``name``, or ``url`` and
                ``config`` are refused as `refer` refuses them.
        """
        self._check_not_started("refer")

        if not interface:
            raise ValueError("interface must not be empty")
        name = _name(name, interface)
        service = GenericService(interface, partial(self._invoke, name), generic=generic)
        if self._generic.get(name, generic) != generic:
            raise ValueError(f"{name} is already referred to with generic={self._generic[name]}")
        self._check_interface(name, interface)
        self._refer_settings(name, url, config)
        self._generic[name] = generic
        self._interfaces[name] = interface

        return service

    async def serve_forever(self) -> None:
        """Serve until the process receives SIGINT or SIGTERM, then return, so that leaving ``async with`` stops the application.

        Another SIGINT or SIGTERM while the application stops makes it stop
        at once, as cancelling does. Where signals cannot be received, such
        as on Windows or outside the main thread, it serves until cancelled.

        Raises:
            RuntimeError: The application has not started.
        """
        if self._config is None or not self._running:
            raise RuntimeError("the application serves once it has started")

        try:
            with anyio.open_signal_receiver(*_SIGNALS) as signals:
                received = await anext(signals)
                _logger.info("Stopping on %s", signal.Signals(received).name)
                self._signalled = True
        except (NotImplementedError, RuntimeError, ValueError):
            # The services serve in their own tasks; this one only waits to be cancelled.
            await anyio.sleep_forever()

    @asynccontextmanager
    async def __asynccontextmanager__(self) -> AsyncGenerator[Self]:
        """Start the application, reading and validating its configuration, and stop it on leaving.

        Services are exported and registered before the references that
        check their providers are checked, so that a reference may call a
        service of the same application; a start that then fails has had its
        services registered for a moment.

        A failure closes what has been opened so far. Stopping, and the
        closing after a failure, takes at most ``shutdown.grace`` in all;
        what still runs then is cancelled. Cancelling the task stops at
        once, without the waits.

        Raises:
            RuntimeError: The application has already started.
            dubbo.config.ConfigError: The configuration cannot be read or is
                invalid, configures a method that its service does not have,
                gives a reference neither ``urls`` nor a registry, or sets a
                URL parameter of a service or reference that is not valid.
            dubbo.extension.ExtensionError: The configuration names an
                extension that is not installed, or one cannot be loaded.
            OSError: An address cannot be bound.
            dubbo.RpcError: ``UNAVAILABLE``: a reference that checks has no
                provider.
            dubbo.transport.zookeeper.ZookeeperError: A ZooKeeper registry
                cannot be reached.
            dubbo.transport.nacos.NacosError: A Nacos registry cannot be
                reached.
        """
        if self._running:
            raise RuntimeError("the application has already started")

        self._running = True

        started = False
        ended: BaseException | None = None
        forced = False

        def stop_at_once(received: signal.Signals) -> None:
            nonlocal forced
            if not forced:
                _logger.info("Stopping at once on a second %s", received.name)
                forced = True
                stopping.cancel()

        # AnyIO receives signals only in a task, while a handler of the loop cancels the scope without one.
        loop = asyncio.get_running_loop()
        try:
            # Entered before what the application opens, so that its deadline bounds the closing of all of it.
            with anyio.CancelScope() as stopping:
                async with AsyncExitStack() as stack:
                    try:
                        await self._start(stack)
                        started = True
                        self._ready = True
                        self._log_started()
                        yield self
                    except BaseException as error:
                        ended = error
                        raise
                    finally:
                        self._ready = False
                        if isinstance(ended, anyio.get_cancelled_exc_class()):
                            # A cancellation of the task, as asyncio's, may reach it once; the closing must see it too.
                            forced = True
                            stopping.cancel()
                        else:
                            stopping.deadline = anyio.current_time() + self._shutdown_budget()
                        if self._signalled:
                            for received in _SIGNALS:
                                loop.add_signal_handler(received, stop_at_once, received)
            if stopping.cancelled_caught and not forced:
                _logger.warning(
                    "Stopping took longer than %.1f seconds; what still ran was cancelled", self._shutdown_budget()
                )
            if started:
                _logger.info("Stopped %s", self._display_name())
            # The scope swallows the cancellation of its deadline, and with it what ended the application.
            if stopping.cancelled_caught and ended is not None:
                raise ended
        finally:
            if self._signalled:
                for received in _SIGNALS:
                    loop.remove_signal_handler(received)
                self._signalled = False
            if not started:
                self._config = None
            self._running = False

    def _display_name(self) -> str:
        return self.config.application.name or "the application"

    def _log_started(self) -> None:
        name = self._display_name()
        served = sorted({f"{url.protocol}://{url.address}" for url in self.exported_urls})
        if served:
            _logger.info("Started %s, serving on %s", name, ", ".join(served))
        else:
            _logger.info("Started %s", name)

    async def _invoke(self, name: str, invocation: Invocation) -> Result:
        try:
            invoker = self._invokers[name]
        except KeyError:
            raise RuntimeError(f"{name} is called only while the application runs") from None

        return await invoker.invoke(invocation)

    async def _start(self, stack: AsyncExitStack) -> None:
        """Open into ``stack`` what the application runs with, in the order that it closes in reverse."""
        # What the extensions of the application share, such as its protocols and the connections to its
        # registries: each opens on first use, and all close after everything else.
        scope = await stack.enter_async_context(ApplicationScope())
        config = await load_config(self._sources, env_prefix=self._env_prefix, code=self._code, scope=scope)
        # From now on, so that the closing after a failure takes the shutdown budget it configures.
        self._config = config
        if config.tls is not None and config.tls.cert_provider is not None:
            provider = config.tls.cert_provider
            try:
                certificates = extensions.get(CertificateProvider, provider)()
            except ExtensionError as error:
                raise ConfigError(f"cannot load certificate provider {provider!r}") from error
            material = await stack.enter_async_context(certificates.open(config.tls))
            if (
                not isinstance(material, TLSConfig)
                or material.cert_provider
                or not any(
                    (
                        material.certfile,
                        material.server_certfile,
                        material.client_certfile,
                        material.server_context,
                        material.client_context,
                        material.cafile,
                        material.client_cafile,
                    )
                )
            ):
                raise ConfigError("a certificate provider must supply concrete TLS settings")
            config = attrs.evolve(config, tls=material)
        self._telemetry = Telemetry(config.application.name or "", config.metrics, config.tracing)
        await stack.enter_async_context(self._telemetry.open(scope))
        services: dict[str, list[URL]] = {}
        for name, service in self._services.items():
            with _configuring("service", name):
                services[name] = service_urls(config, service, scope, name=name)
        # A reference called only generically has no methods it knows.
        definitions = {name: Service(interface=self._interfaces[name], methods=()) for name in self._generic}
        definitions |= self._references
        _warn_unused(config.provider.services, self._services, "provider.services", "export")
        _warn_unused(config.consumer.references, definitions, "consumer.references", "refer to")
        references: dict[str, URL] = {}
        # A reference calls the providers its urls name directly and those its registries hold.
        direct: dict[str, list[URL]] = {}
        registries: dict[str, list[URL]] = {}
        for name, definition in definitions.items():
            with _configuring("reference", name):
                url = references[name] = reference_url(
                    config, definition, scope, name=name, generic=name in self._generic
                )
                direct[name] = direct_urls(config, url, name=name)
                registries[name] = reference_registries(config, name, scope)

        # References first, to close last, so that services can call them while they stop. Calls are refused
        # before each closes.
        directories: dict[str, list[DynamicDirectory]] = {name: [] for name in references}
        limit = config.application.refer_concurrency or 1

        async def open_reference(name: str) -> None:
            url = references[name]
            with _configuring("reference", name):
                factory = partial(
                    refer,
                    url,
                    definitions[name],
                    direct[name],
                    registries[name],
                    generic=None if name in self._references else self._generic[name],
                    directories=directories[name],
                )
                settings = config.consumer.references.get(name)
                init = settings.init if settings is not None and settings.init is not None else config.consumer.init
                if init is False:
                    invoker = _DeferredReference(
                        name, url, factory, directories[name], config.consumer.check_reference_timeout
                    )
                elif limit > 1 and len(references) > 1:
                    # The worker ends once the reference is ready. The scope
                    # both enters and exits its cancel scopes in one task.
                    invoker = await scope.share((refer, name), factory)
                else:
                    invoker = await stack.enter_async_context(factory())
            self._invokers[name] = invoker
            stack.callback(self._invokers.pop, name)

        await map_limited(references.keys(), open_reference, limit)

        # Before serving and after stopping to serve, so that the calls of the services find what it opens.
        if self._lifespan is not None:
            await stack.enter_async_context(self._lifespan(self))

        registered_with: dict[str, list[URL]] = {}
        for name in self._services:
            with _configuring("service", name):
                registered_with[name] = service_registries(config, name, scope)
        delays = {}
        for name in self._services:
            provider_settings = config.provider.services.get(name)
            delay = (
                provider_settings.delay
                if provider_settings is not None and provider_settings.delay is not None
                else config.provider_for(name).delay
            )
            if delay:
                delays[name] = delay
        exported, delayed = await stack.enter_async_context(
            export_services(
                services,
                self._services,
                registered_with,
                scope,
                delays=delays,
                concurrency=config.application.export_concurrency or 1,
            )
        )
        consumer_registries = list(dict.fromkeys(registry for selected in registries.values() for registry in selected))

        def update_urls(urls: tuple[URL, ...]) -> None:
            self._exported = urls

        stack.callback(setattr, self, "_exported", None)
        await stack.enter_async_context(
            register_services(
                config, exported, scope, consumer_registries=consumer_registries, delayed=delayed, on_export=update_urls
            )
        )
        # Stopping tells the callers first, while the services leave the registries and keep serving.
        for name in {url.protocol for urls in services.values() for url in urls if url.protocol != LOCAL_PROTOCOL}:
            stack.callback((await get_protocol(name, scope)).announce_shutdown)
        # After registering, so that a reference to a service of this application finds it.
        await _check_references(references, self._invokers, directories, config.consumer.check_reference_timeout)

    def _refer_settings(self, name: str, url: str | None, config: ReferenceConfig | None) -> None:
        """Have the reference ``name`` take ``config`` and call ``url`` directly, each given for it in code once."""
        if url is not None and self._urls.get(name, url) != url:
            raise ValueError(f"{name} is already referred to at another url")

        if config is not None:
            if name in self._configured_references:
                raise ValueError(f"{name} is already configured in consumer.references")
            if self._configs.get(name, config) != config:
                raise ValueError(f"{name} is already referred to with other settings")
        given_url = self._urls.get(name) if url is None else url
        given = self._configs.get(name) if config is None else config
        if given_url is not None and given is not None and given.urls and given.urls != (given_url,):
            raise ValueError(f"the url and the config of {name} name different providers")

        if config is not None and name not in self._configs:
            self._configs[name] = config
            merge(self._code, {"consumer": {"references": {name: unstructure_config(config)}}})
        if url is not None:
            self._urls.setdefault(name, url)
        # A config that names no provider leaves the url given before or after it.
        if (known := self._urls.get(name)) is not None:
            merge(self._code, {"consumer": {"references": {name: {"urls": [known]}}}})

    def _check_interface(self, name: str, interface: str) -> None:
        if self._interfaces.get(name, interface) != interface:
            raise ValueError(f"{name} already refers to {self._interfaces[name]}")

    def _check_not_started(self, action: str) -> None:
        if self._running:
            raise RuntimeError(f"cannot {action} once the application has started")

    def _shutdown_budget(self) -> float:
        grace = None if self._config is None else self._config.shutdown.grace
        return DEFAULT_SHUTWAIT if grace is None else grace


class _DeferredReference(Invoker):
    """Open and check one reference on demand, once per successful application lifetime."""

    def __init__(
        self,
        name: str,
        url: URL,
        factory: Callable[[], AbstractAsyncContextManager[Invoker]],
        directories: list[DynamicDirectory],
        timeout: float | None,
    ) -> None:
        self._name = name
        self._url = url
        self._factory = factory
        self._directories = directories
        self._timeout = timeout
        self._invoker: Invoker | None = None

    @property
    def url(self) -> URL:
        return self._url

    async def invoke(self, invocation: Invocation) -> Result:
        if self._invoker is None:
            try:
                self._invoker = await self.url.scope.share((_DeferredReference, self), self._open)
            except Exception as error:
                return Result(error=error)
        return await self._invoker.invoke(invocation)

    async def aclose(self) -> None:
        # The application scope owns the reference once it opens.
        self._invoker = None

    @asynccontextmanager
    async def _open(self) -> AsyncGenerator[Invoker]:
        self._directories.clear()
        async with self._factory() as invoker:
            await _check_references(
                {self._name: self.url}, {self._name: invoker}, {self._name: self._directories}, self._timeout
            )
            yield invoker


def _warn_unused(configured: Mapping[str, object], used: Mapping[str, object], where: str, action: str) -> None:
    """Warn of the names ``where`` configures that the application does not ``action``, as a misspelled one."""
    for name in sorted(configured.keys() - used.keys()):
        _logger.warning(
            "%s configures %r, which the application does not %s; names match exactly, case included",
            where,
            name,
            action,
        )


def _name(name: str | None, interface: str) -> str:
    """Return the name a service is exported or referred to with, ``interface`` unless ``name`` is given."""
    if name is None:
        return interface
    if not name:
        raise ValueError("name must not be empty")
    return name


@contextlib.contextmanager
def _configuring(kind: str, name: str) -> Generator[None]:
    """Report a setting of the ``kind`` ``name`` that is not valid as a `ConfigError` that names it."""
    try:
        yield
    except (TypeError, ValueError) as error:
        raise ConfigError(f"{kind} {name!r}: {error}") from error


async def _check_references(
    references: Mapping[str, URL],
    invokers: Mapping[str, Invoker],
    directories: Mapping[str, list[DynamicDirectory]],
    timeout: float | None,
) -> None:
    """Wait a moment for each reference that sets ``check`` to have a provider connected.

    Raises:
        RpcError: ``UNAVAILABLE``: some have none.
    """
    pending = [name for name, url in references.items() if url.get_parameter(CHECK_KEY, boolean, DEFAULT_CHECK)]
    with anyio.move_on_after(_CHECK_GRACE if timeout is None else timeout):
        while pending := [name for name in pending if not invokers[name].available]:
            await anyio.sleep(_CHECK_INTERVAL)

    if pending:
        reasons = []
        for name in sorted(pending):
            if protocol := references[name].parameters.get(PROTOCOL_KEY):
                reasons.append(f"{name} requires protocol {protocol!r}")
            rejected = {error for directory in directories[name] if (error := directory.rejection)}
            reasons.extend(f"{name} rejected providers over {error}" for error in sorted(rejected))
        detail = ". ".join(reasons) or "Set check to false to start without one"
        raise RpcError(Status.UNAVAILABLE, f"no provider of {', '.join(sorted(pending))} is available. {detail}")
