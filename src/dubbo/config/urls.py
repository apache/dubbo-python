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

"""The URLs that the configuration gives each service and reference: those served, called and registered with."""

import os
import re
import uuid
from collections.abc import Collection, Mapping
from typing import TypeVar

import attrs

from dubbo.constants import (
    ACCEPTS_KEY,
    ATTEMPT_FILTER_KEY,
    AUTH_KEY,
    AUTHENTICATOR_KEY,
    BUFFER_KEY,
    DEFAULT_DUBBO_PORT,
    DEFAULT_JAVA_SERIALIZATION,
    DEFAULT_PROTOCOL_HOST,
    DEFAULT_SUBSCRIBE,
    DEFAULT_TRIPLE_PORT,
    ENABLE_EMPTY_PROTECTION_KEY,
    EXPORTER_LISTENER_KEY,
    EXT_PROTOCOL_KEY,
    FILE_CACHE_KEY,
    FILE_CACHE_TTL_KEY,
    INVOKER_LISTENER_KEY,
    IS_EXTRA_KEY,
    KEEP_ALIVE_KEY,
    LOCAL_PROTOCOL,
    MESH_ENABLE_KEY,
    PAYLOAD_KEY,
    PREFER_SERIALIZATION_KEY,
    PREFERRED_PROTOCOL_KEY,
    PROVIDED_BY_KEY,
    REFERENCE_FILTER_KEY,
    REGISTER_KEY,
    REGISTER_MODE_KEY,
    SERIALIZATION_KEY,
    SERVICE_FILTER_KEY,
    SSL_ENABLED_KEY,
    SUBSCRIBE_KEY,
    TOKEN_KEY,
    TRI_CONTENT_TYPE_KEY,
    TRI_CONTENT_TYPES_KEY,
    TRI_HTTP_VERSION_KEY,
    UNLOAD_CLUSTER_RELATED_KEY,
)
from dubbo.extension import ApplicationScope
from dubbo.protocol.media import is_capability, media_type
from dubbo.rpc.definition import Service
from dubbo.url import (
    ADVERTISED_PORT,
    APPLICATION_SCOPE,
    CONFIG_CENTER_URL,
    METADATA_CONSUMER_URL,
    METADATA_REPORT_URL,
    METHOD_CALLBACKS,
    METHOD_POLICIES,
    RPC_CREDENTIALS,
    SERVICE_PAYLOAD,
    SHARED_PORT,
    SSL_CONTEXT,
    TLS_KEY_PASSWORD,
    URL,
    KeyPassword,
    RpcCredentials,
)
from dubbo.utils.converters import boolean, comma_separated, to_milliseconds, to_text

from .exceptions import ConfigError
from .fields import to_url_parameters
from .models import (
    ConsumerConfig,
    DubboConfig,
    MethodConfig,
    ProtocolConfig,
    ProviderConfig,
    ReferenceConfig,
    ServiceConfig,
    TLSConfig,
)

__all__ = [
    "direct_urls",
    "internal_service_urls",
    "reference_registries",
    "reference_url",
    "service_registries",
    "service_urls",
]

T = TypeVar("T")

# The settings of a method that only its providers read, which provider URLs carry to consumers.
_SERVICE_METHOD_FIELDS = ("weight", "deprecated", "executes", "tps", "tps_interval")


def _append_names(
    parameters: dict[str, str], key: str, defaults: tuple[str, ...] | None, local: tuple[str, ...] | None
) -> None:
    """Append local extensions to the defaults. An explicit empty tuple clears inheritance."""
    if defaults and local:
        parameters[key] = ",".join(dict.fromkeys((*defaults, *local)))


def _restrict_media(parameters: dict[str, str], key: str, *layers: tuple[str, ...] | str | None) -> None:
    allowed: set[str] | None = None
    for layer in (*layers, parameters.get(key)):
        if layer is None:
            continue
        names = {media_type(item) for item in layer.split(",")} if isinstance(layer, str) else set(layer)
        allowed = names if allowed is None else allowed.intersection(names)
    if allowed is not None:
        if not allowed:
            raise ConfigError(f"no common Triple content type for {key}")
        parameters[key] = ",".join(sorted(allowed))


def _service_media(
    parameters: dict[str, str], protocol: ProtocolConfig, provider: ProviderConfig, service: ServiceConfig
) -> None:
    _restrict_media(
        parameters,
        TRI_CONTENT_TYPES_KEY,
        protocol.triple.content_types,
        provider.content_types,
        service.content_types,
        *(layer.parameters.get(TRI_CONTENT_TYPES_KEY) for layer in (protocol, provider, service)),
    )
    for name in provider.methods.keys() | service.methods.keys():
        key = f"{name}.{TRI_CONTENT_TYPES_KEY}"
        methods = [layer.methods[name] for layer in (provider, service) if name in layer.methods]
        _restrict_media(
            parameters,
            key,
            *(layer.parameters.get(key) for layer in (protocol, provider, service)),
            *(method.content_types for method in methods),
            *(method.parameters.get(TRI_CONTENT_TYPES_KEY) for method in methods),
        )


def _request_option(parameters: dict[str, str], key: str, *options: str | None) -> None:
    """One scope must make a single choice. A more specific scope may replace it."""
    values = {option for option in options if option is not None}
    if key == TRI_HTTP_VERSION_KEY:
        if not values.issubset({"1.1", "2"}):
            raise ConfigError("Triple HTTP version must be 1.1 or 2")
    else:
        values = {media_type(option) for option in values}
    if len(values) > 1:
        raise ConfigError(f"conflicting settings for {key}")
    if values:
        parameters[key] = values.pop()


def _request_media(
    parameters: dict[str, str], config: DubboConfig, consumer: ConsumerConfig, reference: ReferenceConfig
) -> None:
    protocols = [item for name, item in config.protocols.items() if (item.name or name) == "tri"]
    protocol = protocols[0] if len(protocols) == 1 else config.protocols.get("tri")
    if protocol is not None:
        _request_option(
            parameters,
            TRI_CONTENT_TYPE_KEY,
            protocol.triple.content_type,
            protocol.parameters.get(TRI_CONTENT_TYPE_KEY),
        )
        _request_option(
            parameters,
            TRI_HTTP_VERSION_KEY,
            protocol.triple.http_version,
            protocol.parameters.get(TRI_HTTP_VERSION_KEY),
        )
    for layer in (consumer, reference):
        _request_option(
            parameters,
            TRI_CONTENT_TYPE_KEY,
            layer.content_type,
            layer.triple.content_type,
            layer.parameters.get(TRI_CONTENT_TYPE_KEY),
        )
        _request_option(
            parameters,
            TRI_HTTP_VERSION_KEY,
            layer.http_version,
            layer.triple.http_version,
            layer.parameters.get(TRI_HTTP_VERSION_KEY),
        )
        for key, value in layer.parameters.items():
            if key.endswith("." + TRI_CONTENT_TYPE_KEY):
                _request_option(parameters, key, value)
        for name, method in layer.methods.items():
            key = f"{name}.{TRI_CONTENT_TYPE_KEY}"
            _request_option(
                parameters,
                key,
                method.content_type,
                method.parameters.get(TRI_CONTENT_TYPE_KEY),
                layer.parameters.get(key),
            )


def service_urls(
    config: DubboConfig, service: Service, scope: ApplicationScope, *, name: str | None = None
) -> list[URL]:
    """Return the URL ``service`` is served with on each of its protocols, in the application of ``scope``.

    Its settings are the entry ``name`` of ``provider.services``, its
    interface by default.

    The parameters hold its settings, such as ``service.filter``, the
    service's over the provider's, and those of ``tls``; the attributes hold
    the scope and the configuration center of the application, and the
    server context of ``tls``, if set. Protocols that neither selects are
    all those defined. A ``token`` of true becomes one random token, which
    each protocol shares, and one of false none.

    Raises:
        ConfigError: The configuration of the service names a method it does not have.
    """
    interface = service.interface
    name = name or interface
    provider = config.provider_for(name)
    configured = config.provider.services.get(name) or ServiceConfig()
    _check_methods(f"service {name!r}", configured.methods, service)
    if provider.methods:
        provider = attrs.evolve(provider, methods=_matching_methods(provider.methods, service))

    token = uuid.uuid4().hex
    java_path = configured.use_java_package_as_path
    if java_path is None:
        java_path = provider.use_java_package_as_path
    urls = []
    local_settings = _auth_settings(service, provider, configured) | _policies(provider, configured)
    exposure = configured.scope or provider.scope
    if exposure in ("local", "both") and _enabled(config, name):
        parameters = to_url_parameters(config.shutdown, config.application, provider, configured)
        _append_names(parameters, SERVICE_FILTER_KEY, provider.filters, configured.filters)
        _append_names(parameters, EXPORTER_LISTENER_KEY, provider.listeners, configured.listeners)
        urls.append(
            URL(
                protocol=LOCAL_PROTOCOL,
                path=interface,
                parameters={**_with_token(parameters, token), REGISTER_KEY: "false"},
                attributes={APPLICATION_SCOPE: scope} | local_settings,
            )
        )
    for protocol_name in _service_protocols(config, name):
        protocol = config.protocols[protocol_name]
        scheme = protocol.name or protocol_name
        default_path = service.java_interface if java_path and scheme == "tri" else None
        path = (configured.path or default_path or interface).strip("/")
        prefix = protocol.context_path or provider.context_path
        tls, credentials = _tls_settings(config.tls, server=True, enabled=protocol.ssl_enabled)
        parameters = tls | to_url_parameters(config.shutdown, protocol, config.application, provider, configured)
        if "tri" in (scheme, protocol.ext_protocol):
            _service_media(parameters, protocol, provider, configured)
        _append_names(parameters, SERVICE_FILTER_KEY, provider.filters, configured.filters)
        _append_names(parameters, EXPORTER_LISTENER_KEY, provider.listeners, configured.listeners)
        url = URL(
            protocol=scheme,
            host=protocol.host or DEFAULT_PROTOCOL_HOST,
            port=protocol.port,
            path=f"{prefix.strip('/')}/{path}" if prefix else path,
            parameters=_with_token(parameters, token),
            attributes=_attributes(config, scope) | local_settings | credentials | _advertised_port(config, protocol),
        )
        if configured.payload is not None:
            url = url.replace(attributes={**url.attributes, SERVICE_PAYLOAD: configured.payload})
        extra = parameters.get(EXT_PROTOCOL_KEY)
        if parameters.get(PREFERRED_PROTOCOL_KEY, scheme) not in (scheme, extra):
            raise ConfigError(f"preferred_protocol must name a protocol served by {protocol_name!r}")
        if not extra:
            urls.append(url)
            continue
        if {scheme, extra} != {"tri", "dubbo"}:
            raise ConfigError("ext_protocol needs tri and dubbo on one port")
        port = protocol.port
        if port is None:
            port = DEFAULT_TRIPLE_PORT if scheme == "tri" else DEFAULT_DUBBO_PORT
        if not parameters.get(PREFER_SERIALIZATION_KEY):
            parameters = {SERIALIZATION_KEY: DEFAULT_JAVA_SERIALIZATION, **url.parameters}
        url = url.replace(port=port, parameters=parameters, attributes={**url.attributes, SHARED_PORT: protocol_name})
        additional = {key: value for key, value in parameters.items() if key != EXT_PROTOCOL_KEY}
        secondary = url.replace(protocol=extra, parameters={**additional, IS_EXTRA_KEY: "true"})
        # The Triple server owns the listener and hands Dubbo connections to the other server.
        triple, binary = (url, secondary) if scheme == "tri" else (secondary, url)
        if scheme == "tri":
            binary = binary.replace(parameters={k: v for k, v in binary.parameters.items() if not is_capability(k)})
        urls.extend((triple, binary))

    return urls


def internal_service_urls(config: DubboConfig, services: Collection[str], scope: ApplicationScope) -> dict[str, URL]:
    """Return the URL a service of the framework itself, such as the MetadataService, is served with on each protocol.

    Unless the application selects a protocol or port for its
    MetadataService, the protocols are those that serve the services of the names
    ``services`` gives, keyed by protocol name; of
    several of one name, the first is taken. The parameters hold the
    settings of the protocol, of ``application``, ``shutdown`` and ``tls``,
    so that the service shares the server of ``services``, but none of the
    provider or of a service; the attributes hold the scope and the server
    context of ``tls``, if set. The URLs have no path.
    """
    urls: dict[str, URL] = {}
    names = dict.fromkeys(name for service in services for name in _service_protocols(config, service))
    if not services and config.application.register_consumer:
        names = dict.fromkeys(config.protocols)
    protocols: dict[str, ProtocolConfig] = {}
    for name in names:
        protocol = config.protocols[name]
        protocols.setdefault(protocol.name or name, protocol)
        if protocol.ext_protocol:
            port = protocol.port
            if port is None:
                port = DEFAULT_TRIPLE_PORT if (protocol.name or name) == "tri" else DEFAULT_DUBBO_PORT
            protocols.setdefault(protocol.ext_protocol, attrs.evolve(protocol, port=port))
    application = config.application
    selected = "tri" if application.only_use_metadata_v2 else application.metadata_service_protocol
    if not selected and not services:
        selected = application.protocol or application.parameters.get("application-protocol")
    if selected and protocols:
        protocol = protocols.get(selected)
        if protocol is None:
            protocol = next(
                (p for key, p in config.protocols.items() if (p.name or key) == selected),
                ProtocolConfig(name=selected, host=next(iter(protocols.values())).host),
            )
        protocols = {selected: protocol}
    for protocol_name, protocol in protocols.items():
        if not services and protocol.port is None:
            protocol = attrs.evolve(protocol, port=0)
        tls, credentials = _tls_settings(config.tls, server=True, enabled=protocol.ssl_enabled)
        parameters = tls | to_url_parameters(config.shutdown, protocol, config.application)
        owner = next(
            (
                name
                for name in services
                if any(
                    (config.protocols[key].name or key) == protocol_name
                    or config.protocols[key].ext_protocol == protocol_name
                    for key in _service_protocols(config, name)
                )
            ),
            None,
        )
        provider = to_url_parameters(config.provider_for(owner) if owner else config.provider)
        for key in (ACCEPTS_KEY, BUFFER_KEY, KEEP_ALIVE_KEY, PAYLOAD_KEY):
            if key in provider:
                parameters[key] = provider[key]
        # Internal services use their own message formats.
        parameters.pop(SERIALIZATION_KEY, None)
        parameters.pop(PREFER_SERIALIZATION_KEY, None)
        urls[protocol_name] = URL(
            protocol=protocol_name,
            host=protocol.host or DEFAULT_PROTOCOL_HOST,
            port=application.metadata_service_port or protocol.port,
            parameters=parameters,
            attributes={APPLICATION_SCOPE: scope}
            | credentials
            | ({} if application.metadata_service_port else _advertised_port(config, protocol)),
        )

    return urls


def service_registries(config: DubboConfig, name: str, scope: ApplicationScope) -> list[URL]:
    """Return the URL of each registry the service ``name`` of ``provider.services`` is registered with, in the application of ``scope``.

    Registries that neither the service nor the provider selects are all
    those defined; registration skips those that set ``register`` to false.
    """
    provider = config.provider_for(name)
    service = config.provider.services.get(name) or ServiceConfig()

    names = _first(service.registries, provider.registries, tuple(config.registries))
    return [_registry(config, name, scope) for name in names]


def reference_url(
    config: DubboConfig, service: Service, scope: ApplicationScope, *, name: str | None = None, generic: bool = False
) -> URL:
    """Return the URL of the reference to ``service`` in the application of ``scope``.

    Its settings are the entry ``name`` of ``consumer.references``, its
    interface by default.

    It is ``consumer://{advertised_host}/{interface}``, its host ``None``
    unless ``application.advertised_host`` is set. The parameters hold the
    settings of the reference, such as ``cluster``, and of its calls, which
    provider URLs take; the reference's come over the consumer's, field by
    field within ``triple``, and those of ``tls``, but not the settings of
    methods that only providers read, such as ``weight``, which would
    replace those of providers. The attributes hold the scope and the
    configuration center of the application, and the client context of
    ``tls``, if set.

    A ``generic`` reference calls methods by name, beyond those of
    ``service``, so its configuration may name any method.

    Raises:
        ConfigError: The configuration of the reference names a method the
            service does not have, and the reference is not generic.
    """
    interface = service.interface
    name = name or interface
    consumer = config.consumer
    reference = consumer.references.get(name) or ReferenceConfig()
    if not generic:
        _check_methods(f"reference {name!r}", reference.methods, service)

    if consumer.methods:
        defaults = consumer.methods if generic else _matching_methods(consumer.methods, service)
        consumer = attrs.evolve(consumer, methods=_consumer_methods(defaults))
    methods = _consumer_methods(reference.methods)
    local_settings = _auth_settings(service, consumer, reference) | _policies(consumer, reference)
    callbacks: dict[str, dict[str, str]] = {}
    for layer in (consumer.methods, methods):
        for method, options in layer.items():
            for event in ("on_invoke", "on_return", "on_throw"):
                if name := getattr(options, event):
                    callbacks.setdefault(method, {})[event] = name
    if callbacks:
        local_settings[METHOD_CALLBACKS] = callbacks
    enabled = reference.ssl_enabled if reference.ssl_enabled is not None else consumer.ssl_enabled
    tls, credentials = _tls_settings(config.tls, server=False, enabled=enabled)
    parameters = tls | to_url_parameters(
        config.shutdown, config.application, consumer, attrs.evolve(reference, methods=methods)
    )
    _request_media(parameters, config, consumer, reference)
    _append_names(parameters, REFERENCE_FILTER_KEY, consumer.filters, reference.filters)
    _append_names(parameters, ATTEMPT_FILTER_KEY, consumer.attempt_filters, reference.attempt_filters)
    _append_names(parameters, INVOKER_LISTENER_KEY, consumer.listeners, reference.listeners)
    if (reference.scope or consumer.scope) == "local":
        if (
            reference.urls
            or reference.registries
            or reference.protocol
            or boolean(parameters.get(MESH_ENABLE_KEY, "false"))
        ):
            raise ConfigError("a local reference cannot select remote urls, registries or a protocol")
        return URL(
            protocol=LOCAL_PROTOCOL,
            path=interface,
            parameters=parameters,
            attributes={APPLICATION_SCOPE: scope} | local_settings,
        )
    return URL(
        protocol="consumer",
        host=config.application.advertised_host,
        path=interface,
        parameters=parameters,
        attributes=_attributes(config, scope) | local_settings | credentials,
    )


def direct_urls(config: DubboConfig, reference: URL, *, name: str | None = None) -> list[URL]:
    """Return the URLs of the providers that the reference ``reference`` calls directly, if it names any in ``urls``.

    Its settings are the entry ``name`` of ``consumer.references``, its
    interface by default. Each has the name of the service as its path when
    it has none.
    """
    interface = reference.path
    consumer = config.consumer
    settings = consumer.references.get(name or interface) or ReferenceConfig()
    urls = [URL.parse(text) for text in settings.urls or ()]
    if reference.get_parameter(MESH_ENABLE_KEY, boolean, False):
        if settings.registries or len(urls) > 1 or (urls and urls[0].protocol != "tri"):
            raise ConfigError("mesh discovery takes one Triple endpoint and no registries")
        if not urls:
            services = reference.get_parameter(PROVIDED_BY_KEY, comma_separated, ())
            if len(services) != 1:
                raise ConfigError("mesh discovery requires exactly one provided_by service")
            namespace = (
                settings.provider_namespace or consumer.provider_namespace or os.getenv("POD_NAMESPACE") or "default"
            )
            domain = (os.getenv("CLUSTER_DOMAIN") or "cluster.local").rstrip(".")
            labels = [services[0], namespace, "svc", *domain.split(".")]
            host = ".".join(labels)
            if len(host) > 253 or any(
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", item) for item in labels
            ):
                raise ConfigError("invalid mesh service name, namespace or cluster domain")
            urls = [URL(protocol="tri", host=host, port=settings.provider_port or consumer.provider_port or 80)]
    elif reference.get_parameter(UNLOAD_CLUSTER_RELATED_KEY, boolean, False):
        raise ConfigError("unload_cluster_related requires mesh_enable")

    return [url.replace(path=url.path or interface) for url in urls]


def reference_registries(config: DubboConfig, name: str, scope: ApplicationScope) -> list[URL]:
    """Return the URL of each registry the reference ``name`` of ``consumer.references`` discovers providers in, in the application of ``scope``.

    A reference that sets ``urls`` discovers only in the registries it
    selects itself, if any. Registries that neither the reference nor the
    consumer selects are all those defined, less those that set
    ``subscribe`` to false.

    Raises:
        ConfigError: A reference without ``urls`` selects no registry, or
            none of those selected subscribes.
    """
    consumer = config.consumer
    reference = consumer.references.get(name) or ReferenceConfig()
    mesh = boolean(to_url_parameters(consumer, reference).get(MESH_ENABLE_KEY, "false"))
    if (reference.scope or consumer.scope) == "local" or mesh:
        return []
    owner = f"reference {name!r}"

    if reference.urls:
        names = reference.registries or ()
    else:
        names = _first(reference.registries, consumer.registries, tuple(config.registries))
        if not names:
            raise ConfigError(f"{owner} needs urls, as in [tri://127.0.0.1:50051], or a registry")
    registries = [_registry(config, name, scope) for name in names]
    subscribed = [url for url in registries if url.get_parameter(SUBSCRIBE_KEY, boolean, DEFAULT_SUBSCRIBE)]
    if registries and not subscribed:
        raise ConfigError(f"{owner} subscribes to none of its registries, which all set subscribe to false")

    return subscribed


def _policies(defaults: ConsumerConfig | ProviderConfig, local: ReferenceConfig | ServiceConfig) -> dict[str, object]:
    # Remote provider URLs and governance updates cannot select local code.
    policies: dict[str, dict[str, str]] = {}
    keys = ("validation", "cache", "mock") if isinstance(local, ReferenceConfig) else ("validation", "cache")
    for layer in (defaults, local):
        for method, options in (("", layer), *layer.methods.items()):
            for key in keys:
                if value := getattr(options, key):
                    policies.setdefault(method, {})[key] = value
    return {METHOD_POLICIES: policies} if policies else {}


def _auth_settings(
    service: Service, defaults: ConsumerConfig | ProviderConfig, local: ReferenceConfig | ServiceConfig
) -> dict[str, object]:
    parameters = to_url_parameters(defaults, local)
    if not boolean(parameters.get(AUTH_KEY, "false")):
        return {}
    scheme = parameters.get(AUTHENTICATOR_KEY, "basic")
    if scheme == "basic":
        identity = local.username if local.username is not None else defaults.username
        secret = local.password if local.password is not None else defaults.password
        if not identity or ":" in identity or not secret:
            raise ConfigError("basic auth needs a username without colons and a password")
    elif scheme == "accesskey":
        identity = local.access_key_id if local.access_key_id is not None else defaults.access_key_id
        secret = local.secret_access_key if local.secret_access_key is not None else defaults.secret_access_key
        if not identity or not secret:
            raise ConfigError("accesskey auth needs access_key_id and secret_access_key")
    else:
        raise ConfigError(f"unknown authenticator {scheme!r}")
    return {RPC_CREDENTIALS: RpcCredentials(service.java_interface or service.interface, scheme, identity, secret)}


def _with_token(parameters: dict[str, str], generated: str) -> dict[str, str]:
    """Return ``parameters`` with a ``token`` of true replaced by ``generated``, and one of false left out."""
    match parameters.get(TOKEN_KEY):
        case "true":
            return parameters | {TOKEN_KEY: generated}
        case "false":
            return {key: value for key, value in parameters.items() if key != TOKEN_KEY}
        case _:
            return parameters


def _enabled(config: DubboConfig, name: str) -> bool:
    configured = config.provider.services.get(name) or ServiceConfig()
    export = configured.export if configured.export is not None else config.provider_for(name).export
    return export is not False


def _service_protocols(config: DubboConfig, name: str) -> tuple[str, ...]:
    """Return the names of the protocols the service ``name`` of ``provider.services`` is served with."""
    provider = config.provider_for(name)
    configured = config.provider.services.get(name) or ServiceConfig()
    if not _enabled(config, name) or (configured.scope or provider.scope) in ("local", "none"):
        return ()
    return _first(configured.protocols, provider.protocols, tuple(config.protocols))


def _registry(config: DubboConfig, name: str, scope: ApplicationScope) -> URL:
    # The MetadataService of instances is called with the TLS settings of the application.
    tls, credentials = _tls_settings(config.tls, server=False, enabled=config.consumer.ssl_enabled)
    consumer = URL(
        protocol="consumer",
        parameters=tls,
        attributes={APPLICATION_SCOPE: scope} | credentials,
    )
    attributes: dict[str, object] = {APPLICATION_SCOPE: scope, METADATA_CONSUMER_URL: consumer}
    registry = config.registries[name]
    url = _cache_settings(config, registry.to_url())
    protection = config.application.enable_empty_protection
    if protection is not None and ENABLE_EMPTY_PROTECTION_KEY not in url.parameters:
        url = url.update_parameters({ENABLE_EMPTY_PROTECTION_KEY: to_text(protection)})
    mode = config.application.register_mode
    if mode is not None and REGISTER_MODE_KEY not in url.parameters:
        url = url.update_parameters({REGISTER_MODE_KEY: str(mode)})

    report = config.metadata_reports.get(name, config.metadata_report)
    if report is not None and report.registry in (None, name):
        attributes[METADATA_REPORT_URL] = _cache_settings(config, report.to_url()).replace(
            attributes={APPLICATION_SCOPE: scope}
        )
    elif registry.use_as_metadata_center is False:
        centers = [r for r in config.registries.values() if r.use_as_metadata_center]
        if len(centers) > 1:
            raise ConfigError(f"registry {name!r} has several metadata centers, select one with metadata_report")
        attributes[METADATA_REPORT_URL] = (
            _cache_settings(config, centers[0].to_url()).replace(attributes={APPLICATION_SCOPE: scope})
            if centers
            else None
        )

    return url.replace(attributes=attributes)


def _cache_settings(config: DubboConfig, url: URL) -> URL:
    settings = {}
    application = config.application
    if application.enable_file_cache is not None:
        settings[FILE_CACHE_KEY] = to_text(application.enable_file_cache)
    if application.file_cache_ttl is not None:
        settings[FILE_CACHE_TTL_KEY] = to_milliseconds(application.file_cache_ttl)
    return url.update_parameters(settings)


def _attributes(config: DubboConfig, scope: ApplicationScope) -> dict[str, object]:
    attributes: dict[str, object] = {APPLICATION_SCOPE: scope}
    if config.config_center is not None:
        attributes[CONFIG_CENTER_URL] = config.config_center.to_url().replace(attributes={APPLICATION_SCOPE: scope})

    return attributes


def _advertised_port(config: DubboConfig, protocol: ProtocolConfig) -> dict[str, object]:
    port = protocol.advertised_port or config.application.advertised_port
    return {} if port is None else {ADVERTISED_PORT: port}


def _tls_settings(
    tls: TLSConfig | None, *, server: bool, enabled: bool | None
) -> tuple[dict[str, str], dict[str, object]]:
    """Resolve the files of one side, keeping its secrets outside the URL text."""
    if enabled is False:
        return {SSL_ENABLED_KEY: "false"}, {}
    if tls is None:
        return ({SSL_ENABLED_KEY: "true"} if enabled else {}), {}
    cert = tls.server_certfile if server else tls.client_certfile
    key = tls.server_keyfile if server else tls.client_keyfile
    ca = tls.server_cafile if server else tls.client_cafile
    password = tls.server_key_password if server else tls.client_key_password
    if password is None:
        password = tls.key_password
    context = tls.server_context if server else tls.client_context
    attributes: dict[str, object] = {}
    if context is not None:
        attributes[SSL_CONTEXT] = context
    elif password is not None:
        attributes[TLS_KEY_PASSWORD] = KeyPassword(password)
    effective = attrs.evolve(tls, certfile=cert or tls.certfile, keyfile=key or tls.keyfile, cafile=ca or tls.cafile)
    return {SSL_ENABLED_KEY: "true"} | to_url_parameters(effective), attributes


def _matching_methods(configured: Mapping[str, MethodConfig], service: Service) -> dict[str, MethodConfig]:
    return {m.name: configured[m.name] for m in service.methods if m.name in configured}


def _consumer_methods(configured: Mapping[str, MethodConfig]) -> dict[str, MethodConfig]:
    return {name: attrs.evolve(method, **dict.fromkeys(_SERVICE_METHOD_FIELDS)) for name, method in configured.items()}


def _check_methods(owner: str, configured: Mapping[str, object], service: Service) -> None:
    names = {method.name for method in service.methods}
    unknown = sorted(set(configured) - names)
    if unknown:
        raise ConfigError(
            f"{owner} configures methods it does not have: {', '.join(unknown)}; its methods are {', '.join(sorted(names))}"
        )


def _first(*values: tuple[T, ...] | None) -> tuple[T, ...]:
    """Return the first of ``values`` that is not ``None``, else an empty tuple."""
    return next((value for value in values if value is not None), ())
