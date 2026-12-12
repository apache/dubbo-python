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

"""How a registry gives a reference the providers it holds, selected and completed, and holds the reference as a consumer."""

import logging
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Collection, Iterable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager, suppress

import anyio
import attrs
from anyio.abc import TaskStatus

from dubbo.cluster.configurator import Overrides
from dubbo.constants import (
    APPLICATION_KEY,
    APPLICATION_VERSION_KEY,
    AUTH_KEY,
    AUTHENTICATOR_KEY,
    CATEGORY_KEY,
    CHECK_KEY,
    CONSUMERS_CATEGORY,
    DUBBO_VERSION_KEY,
    EXT_PROTOCOL_KEY,
    GENERIC_KEY,
    GROUP_KEY,
    INTERFACE_KEY,
    IS_EXTRA_KEY,
    LAYER_KEY,
    METHODS_KEY,
    OWNER_KEY,
    PREFER_SERIALIZATION_KEY,
    PREFERRED_PROTOCOL_KEY,
    PROTOCOL_KEY,
    PROVIDERS_CATEGORY,
    RELEASE_KEY,
    REMOTE_APPLICATION_KEY,
    SERIALIZATION_KEY,
    SIDE_KEY,
    TAG_KEY,
    TIMESTAMP_KEY,
    TRI_CONTENT_TYPE_KEY,
    TRI_CONTENT_TYPES_KEY,
    TRI_HTTP1_PORT_KEY,
    TRI_HTTP_VERSION_KEY,
    URL_MERGE_PROCESSOR_KEY,
    VERSION_KEY,
)
from dubbo.extension import extensions
from dubbo.protocol import Protocol
from dubbo.protocol.media import http1_port
from dubbo.rpc.definition import Service
from dubbo.url import CONFIG_CENTER_URL, PROVIDER_URL, URL
from dubbo.utils import Latest, backoff, create_background_task_group
from dubbo.utils.converters import comma_separated, is_true

from .base import RegistryMode, URLMergeProcessor, get_interface_registry, registry_mode
from .registration import published_parameters, registered_parameters, registers, simplified
from .retry import Deferred, check_center

__all__ = ["Consumer", "register_consumer"]

_logger = logging.getLogger(__name__)

_ENABLED_KEY = "enabled"
_DISABLED_KEY = "disabled"
# What a provider says about itself, which the parameters of the calls do not replace.
_PROVIDER_FIRST = (
    GROUP_KEY,
    VERSION_KEY,
    TAG_KEY,
    METHODS_KEY,
    RELEASE_KEY,
    DUBBO_VERSION_KEY,
    TIMESTAMP_KEY,
    _ENABLED_KEY,
    _DISABLED_KEY,
)
# Parameters of the URL of a reference that its registered consumer URL publishes.
_CONSUMER_PUBLISHED_KEYS = (
    APPLICATION_KEY,
    APPLICATION_VERSION_KEY,
    GROUP_KEY,
    VERSION_KEY,
    TAG_KEY,
    LAYER_KEY,
    OWNER_KEY,
)
# Parameters that simplified consumer URLs keep.
_CONSUMER_KEYS = frozenset(
    {APPLICATION_KEY, VERSION_KEY, GROUP_KEY, DUBBO_VERSION_KEY, RELEASE_KEY, CATEGORY_KEY, CHECK_KEY}
)


@attrs.define(frozen=True, kw_only=True)
class Consumer:
    """The service a reference calls, which selects and completes the URLs of providers.

    Attributes:
        interface: Interface name of the service.
        group: Group of the service; ``*`` accepts any, and commas separate several.
        version: Version of the service; ``*`` accepts any.
        parameters: Parameters of the calls, which provider URLs take.
        attributes: Attributes of the reference, which provider URLs take.
        java_interface: Additional name to discover for Triple providers.
    """

    interface: str
    group: str | None
    version: str | None
    parameters: Mapping[str, str]
    attributes: Mapping[str, object] = attrs.field(factory=dict)
    java_interface: str | None = None

    _processor: URLMergeProcessor | None = attrs.field(default=None, init=False, eq=False, repr=False)

    def __attrs_post_init__(self) -> None:
        name = self.parameters.get(URL_MERGE_PROCESSOR_KEY, "default")
        if name != "default":
            object.__setattr__(self, "_processor", extensions.get(URLMergeProcessor, name)())

    def accepts_protocol(self, protocol: str) -> bool:
        """Return whether the reference allows a direct or discovered provider of this protocol."""
        wanted = comma_separated(self.parameters.get(PROTOCOL_KEY, ""))
        return not wanted or "*" in wanted or protocol in wanted

    def select_protocol(self, provider: URL) -> URL | None:
        """Resolve a shared port before opening connections. An explicit protocol takes precedence."""
        offered = provider.parameters
        extra = comma_separated(offered.get(EXT_PROTOCOL_KEY, ""))
        wanted = comma_separated(self.parameters.get(PROTOCOL_KEY, ""))
        preferred = offered.get(PREFERRED_PROTOCOL_KEY)
        if wanted and "*" not in wanted:
            for name in wanted:
                if name == provider.protocol or name in extra:
                    return provider if name == provider.protocol else provider.replace(protocol=name)
            return None
        if preferred and preferred in extra:
            return provider.replace(protocol=preferred)
        if is_true(offered.get(IS_EXTRA_KEY)) and preferred != provider.protocol:
            return None
        return provider

    def prepare(self, provider: URL) -> URL | None:
        """Return the URL to call ``provider`` with, or ``None`` if it does not serve this service.

        The URL keeps the provider's address and path. Its parameters are the
        parameters of the calls, over those that providers publish for their
        consumers, such as ``timeout`` and ``token``. Where the provider says
        what it is, such as its methods, the provider's value wins; the tag,
        group and version are the provider's alone, as the reference's may
        name several or ``*``. Its application becomes
        ``remote.application``. The attribute ``PROVIDER_URL`` keeps
        ``provider`` as it is, with every parameter.
        """
        selected = self.select_protocol(provider)
        if selected is None:
            return None
        reason = self._rejection(selected)
        if reason is not None:
            _logger.debug(
                "Excluded %s://%s for %s due to %s", provider.protocol, provider.address, self.interface, reason
            )
            return None
        return self._call_url(selected, published_parameters(selected.parameters), named_by_provider=True)

    def direct(self, provider: URL) -> URL:
        """Return the URL to call ``provider``, a provider the reference names itself, with.

        It is made as `prepare` makes one, but keeps every parameter
        ``provider`` is written with, and the group and version it does not
        name are the reference's.
        """
        return self._call_url(provider, dict(provider.parameters), named_by_provider=False)

    @asynccontextmanager
    async def watch(
        self, subscription: AbstractAsyncContextManager[AsyncIterator[list[URL]]], url: URL
    ) -> AsyncGenerator[AsyncIterator[list[URL]]]:
        """Watch the URLs to call the providers of this service with, among the provider URLs of ``subscription``.

        The override rules of the configuration center of ``url``, the URL of
        the reference, apply to them, if it has one, and a change of the
        rules gives the URLs again. A provider whose URL, after the rules,
        sets ``disabled`` true, or else ``enabled`` false, is left out.
        """
        prepare = self._preparing()
        if CONFIG_CENTER_URL not in url.attributes:
            async with subscription as snapshots:
                yield ([url for url in prepare(urls) if _enabled(url)] async for urls in snapshots)
            return

        latest: Latest[list[URL]] = Latest()
        prepared: list[URL] | None = None

        def publish() -> None:
            if prepared is not None:
                latest.publish([url for url in overrides.configure(prepared) if _enabled(url)])

        async def receive(snapshots: AsyncIterator[list[URL]]) -> None:
            nonlocal prepared
            try:
                async for urls in snapshots:
                    prepared = prepare(urls)
                    publish()
            except Exception as error:
                latest.close(error)
            else:
                latest.close()

        overrides = Overrides(url, "consumer", publish)
        async with overrides, subscription as snapshots, create_background_task_group() as task_group:
            task_group.start_soon(receive, snapshots)
            yield aiter(latest)
            task_group.cancel_scope.cancel()

    def _call_url(self, provider: URL, parameters: dict[str, str], *, named_by_provider: bool) -> URL:
        """Return the URL to call ``provider`` with, from the provider's ``parameters``, as `prepare` and `direct` tell."""
        offered = provider.parameters
        local = {key: value for key, value in self.parameters.items() if key != TAG_KEY}
        # Only the local reference selects an extension. The endpoint and
        # its identity still come from the selected provider.
        if self._processor is None:
            parameters |= local
        else:
            parameters = dict(self._processor.merge(parameters, local))
            for key in _PROVIDER_FIRST:
                if key not in offered:
                    parameters.pop(key, None)
            if not named_by_provider:
                for key in (GROUP_KEY, VERSION_KEY):
                    if key in self.parameters:
                        parameters[key] = self.parameters[key]
        for key in (AUTH_KEY, AUTHENTICATOR_KEY, URL_MERGE_PROCESSOR_KEY):
            parameters.pop(key, None)
            if key in self.parameters:
                parameters[key] = self.parameters[key]
        parameters |= {key: offered[key] for key in _PROVIDER_FIRST if key in offered}
        # Request options are local. Registry snapshots only narrow the available formats.
        if named_by_provider:
            for key in tuple(parameters):
                if key in (TRI_CONTENT_TYPE_KEY, TRI_HTTP_VERSION_KEY) or key.endswith("." + TRI_CONTENT_TYPE_KEY):
                    parameters.pop(key)
            for key, value in self.parameters.items():
                if key in (TRI_CONTENT_TYPE_KEY, TRI_HTTP_VERSION_KEY) or key.endswith("." + TRI_CONTENT_TYPE_KEY):
                    parameters[key] = value
        if SERIALIZATION_KEY in self.parameters:
            # An explicit reference setting takes precedence over advertised preferences.
            parameters.pop(PREFER_SERIALIZATION_KEY, None)
        # The group and version only choose providers; a call names those of the provider, none when it has none.
        if named_by_provider:
            for key in (GROUP_KEY, VERSION_KEY):
                if key not in offered:
                    parameters.pop(key, None)
        if APPLICATION_KEY in offered:
            parameters[REMOTE_APPLICATION_KEY] = offered[APPLICATION_KEY]

        port = provider.port
        if provider.protocol == "tri" and parameters.get(TRI_HTTP_VERSION_KEY) == "1.1":
            target = offered.get(TRI_HTTP1_PORT_KEY)
            if target is not None and TRI_CONTENT_TYPES_KEY + ".h1" in offered:
                # A malformed port only disqualifies this endpoint for HTTP/1.1 in the media router.
                with suppress(ValueError):
                    port = http1_port(target)
        return URL(
            protocol=provider.protocol,
            host=provider.host,
            port=port,
            path=provider.path or self.interface,
            parameters=parameters,
            attributes={**self.attributes, PROVIDER_URL: provider},
        )

    def _preparing(self) -> Callable[[list[URL]], list[URL]]:
        """Return what prepares the providers of each snapshot, reusing what it prepared for the snapshot before."""
        last: dict[URL, URL | None] = {}

        def prepare(urls: list[URL]) -> list[URL]:
            nonlocal last
            last = {url: last[url] if url in last else self.prepare(url) for url in urls}
            return [prepared for url in urls if (prepared := last[url]) is not None]

        return prepare

    def _rejection(self, provider: URL) -> str | None:
        parameters = provider.parameters
        interface = parameters.get(INTERFACE_KEY) or provider.path
        if interface != self.interface and not (provider.protocol == "tri" and interface == self.java_interface):
            return "interface mismatch"
        if parameters.get(CATEGORY_KEY, PROVIDERS_CATEGORY) != PROVIDERS_CATEGORY:
            return "category mismatch"
        if provider.host is None:
            return "missing host"
        if not self.accepts_protocol(provider.protocol):
            return "protocol mismatch"
        if provider.protocol not in extensions.names(Protocol):
            return "unsupported protocol"
        if not _group_accepts(self.group, parameters.get(GROUP_KEY)):
            return "group mismatch"
        if self.version != "*" and (self.version or "") != parameters.get(VERSION_KEY, ""):
            return "version mismatch"

        return None


def _enabled(url: URL) -> bool:
    """Return whether the provider ``url`` takes calls: by ``disabled`` if it has one, else by ``enabled``, true when absent."""
    parameters = url.parameters
    enabled = (
        not is_true(parameters[_DISABLED_KEY])
        if _DISABLED_KEY in parameters
        else is_true(parameters.get(_ENABLED_KEY, "true"))
    )
    _logger.debug(
        "%s %s://%s for %s",
        "Selected" if enabled else "Excluded disabled provider",
        url.protocol,
        url.address,
        parameters.get(INTERFACE_KEY) or url.path,
    )
    return enabled


def _group_accepts(wanted: str | None, group: str | None) -> bool:
    if wanted == "*":
        return True
    if wanted and "," in wanted:
        return (group or "") in comma_separated(wanted)
    return (wanted or "") == (group or "")


@asynccontextmanager
async def register_consumer(
    url: URL, definition: Service, registries: Iterable[URL], *, generic: str | None
) -> AsyncGenerator[None]:
    """Register the reference ``url`` as a consumer until the context exits.

    It is registered in the ``consumers`` category of those of
    ``registries`` that register by interface and do not set ``register``
    to false; a registry URL with ``simplified=true`` gets only the
    parameters that identify the consumer. A reference of a ``generic``
    mode, which calls methods by name without a contract, is registered
    with that mode, such as ``generic=true``, and no ``methods``.
    """
    consumer = _consumer_url(url, [method.name for method in definition.methods], generic=generic)
    async with AsyncExitStack() as stack:
        for registry in registries:
            if registers(registry) and registry_mode(registry) is not RegistryMode.INSTANCE:
                registered = _registered_consumer_url(consumer, registry)
                task_group = await stack.enter_async_context(create_background_task_group())
                stack.callback(task_group.cancel_scope.cancel)
                await task_group.start(_register, registry, registered)

        yield


async def _register(registry: URL, url: URL, *, task_status: TaskStatus[None]) -> None:
    """Keep this consumer registered, retrying an unavailable optional registry."""
    delays = backoff()
    started = False
    while True:
        try:
            async with AsyncExitStack() as stack:
                with check_center(registry):
                    client = await get_interface_registry(registry)
                    await stack.enter_async_context(client.register(url))
                if not started:
                    task_status.started()
                await anyio.sleep_forever()
        except Deferred as error:
            if not started:
                task_status.started()
                started = True
            delay = next(delays)
            _logger.warning("%s, retrying consumer registration in %.1f seconds", error, delay)
            await anyio.sleep(delay)


def _consumer_url(url: URL, methods: Collection[str], *, generic: str | None) -> URL:
    """Return the URL that registries publish for the reference ``url``, in the ``consumers`` category."""
    parameters = {key: value for key, value in url.parameters.items() if key in _CONSUMER_PUBLISHED_KEYS}
    parameters |= registered_parameters(methods)
    if generic is not None:
        del parameters[METHODS_KEY]
        parameters[GENERIC_KEY] = generic
    parameters |= {SIDE_KEY: "consumer", CATEGORY_KEY: CONSUMERS_CATEGORY, CHECK_KEY: "false", INTERFACE_KEY: url.path}

    return URL(protocol="consumer", host=url.host, path=url.path, parameters=parameters)


def _registered_consumer_url(url: URL, registry: URL) -> URL:
    """Return ``url`` as ``registry`` takes it: whole, or simplified to what identifies the consumer."""
    if not simplified(registry):
        return url

    return url.replace(parameters={key: value for key, value in url.parameters.items() if key in _CONSUMER_KEYS})
