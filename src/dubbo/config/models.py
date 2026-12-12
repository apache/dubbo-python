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

import os
import re
import ssl
from collections.abc import Mapping
from typing import Self

import attrs
from attrs import converters, validators

from dubbo.constants import (
    ACCEPTS_KEY,
    ACCESSLOG_KEY,
    ACTIVES_KEY,
    APPLICATION_KEY,
    APPLICATION_VERSION_KEY,
    ARCHITECTURE_KEY,
    ATTEMPT_FILTER_KEY,
    AUTH_KEY,
    AUTHENTICATOR_KEY,
    BACKUP_KEY,
    BUFFER_KEY,
    CA_CERT_FILE_KEY,
    CHECK_KEY,
    CLIENT_KEY,
    CLUSTER_KEY,
    CONNECT_TIMEOUT_KEY,
    CONNECTIONS_KEY,
    CYCLE_REPORT_INTERVAL_KEY,
    CYCLE_REPORT_KEY,
    DEFAULT_CONFIG_CENTER_TIMEOUT,
    DEFAULT_PROTOCOL,
    DEPRECATED_KEY,
    DOCUMENT_KEY,
    DYNAMIC_KEY,
    EMPTY_PROTECTION_TIMEOUT_KEY,
    ENABLE_EMPTY_PROTECTION_KEY,
    ENVIRONMENT_KEY,
    EXECUTES_KEY,
    EXECUTOR_KEY,
    EXECUTOR_MANAGEMENT_MODE_KEY,
    EXHAUSTED_LISTENERS_KEY,
    EXPORTER_LISTENER_KEY,
    EXT_PROTOCOL_KEY,
    EXTRA_KEYS_KEY,
    FILE_KEY,
    FORKS_KEY,
    GROUP_KEY,
    HEARTBEAT_KEY,
    HEARTBEAT_TIMEOUT_KEY,
    INVOKER_LISTENER_KEY,
    KEEP_ALIVE_KEY,
    LAYER_KEY,
    LAZY_KEY,
    LOADBALANCE_KEY,
    MAX_CONCURRENT_CALLS_KEY,
    MERGER_KEY,
    MESH_ENABLE_KEY,
    NAMESPACE_KEY,
    ORGANIZATION_KEY,
    OWNER_KEY,
    PAYLOAD_KEY,
    PREFER_SERIALIZATION_KEY,
    PREFERRED_KEY,
    PREFERRED_PROTOCOL_KEY,
    PROTOCOL_KEY,
    PROVIDED_BY_KEY,
    QUEUES_KEY,
    RECONNECT_INTERVAL_KEY,
    RECONNECT_KEY,
    REFERENCE_FILTER_KEY,
    REGISTER_KEY,
    REGISTER_MODE_KEY,
    REPORT_DEFINITION_KEY,
    REPORT_METADATA_KEY,
    RETRIES_KEY,
    RETRY_PERIOD_KEY,
    RETRY_TIMES_KEY,
    RETURN_KEY,
    ROUTER_KEY,
    SENT_KEY,
    SERIALIZATION_KEY,
    SERVICE_FILTER_KEY,
    SESSION_KEY,
    SHARE_CONNECTIONS_KEY,
    SHUTWAIT_KEY,
    SIMPLIFIED_KEY,
    STICKY_KEY,
    SUBSCRIBE_KEY,
    SYNC_REPORT_KEY,
    TAG_KEY,
    THREADS_KEY,
    TIMEOUT_KEY,
    TLS_CERT_FILE_KEY,
    TLS_KEY_FILE_KEY,
    TLS_SERVER_NAME_KEY,
    TOKEN_KEY,
    TPS_INTERVAL_KEY,
    TPS_KEY,
    TRIPLE_KEY,
    UNLOAD_CLUSTER_RELATED_KEY,
    URL_MERGE_PROCESSOR_KEY,
    VERSION_KEY,
    WARMUP_KEY,
    WEIGHT_KEY,
    ZONE_KEY,
    MetadataType,
    RegistryMode,
)
from dubbo.protocol.media import media_type, media_types
from dubbo.url import URL
from dubbo.utils.converters import boolean, comma_separated, milliseconds, to_milliseconds

from .fields import (
    check_address_keys,
    check_url_keys,
    env_variable,
    names,
    non_negative,
    positive,
    string_map,
    to_url_parameters,
    url_nested,
    url_parameter,
)
from .triple import TripleConfig

__all__ = [
    "ApplicationConfig",
    "ConfigCenterConfig",
    "ConsumerConfig",
    "DubboConfig",
    "DubboProtocolConfig",
    "MetadataReportConfig",
    "MethodConfig",
    "MetricsConfig",
    "ProtocolConfig",
    "ProviderConfig",
    "ReferenceConfig",
    "RegistryConfig",
    "ServiceConfig",
    "ShutdownConfig",
    "TLSConfig",
    "TracingConfig",
]


# Scheme, authority, then the path and query, of an address with comma-separated hosts.
_ADDRESS = re.compile(r"(?P<scheme>[^:/?]+)://(?P<authority>[^/?]*)(?P<rest>.*)", re.DOTALL)


def _address_url(address: str) -> URL:
    """Return the URL of an address, the hosts after the first moved to ``backup``.

    Raises:
        ValueError: The address has no scheme or host, an empty host, or
            lists further hosts both after commas and in ``backup``.
    """
    match = _ADDRESS.fullmatch(address.strip())
    if match is None:
        raise ValueError("needs a scheme, as in zookeeper://127.0.0.1:2181")

    # The first host stays in the URL; the others go to the backup parameter.
    userinfo, at, hosts = match["authority"].rpartition("@")
    host, *backups = hosts.split(",")
    if not all(backups):
        raise ValueError("lists an empty host")

    url = URL.parse(f"{match['scheme']}://{userinfo}{at}{host}{match['rest']}")
    if url.host is None:
        raise ValueError("needs a host, as in zookeeper://127.0.0.1:2181")
    if not backups:
        return url

    if BACKUP_KEY in url.parameters:
        raise ValueError(f"lists further hosts both after commas and in {BACKUP_KEY!r}")
    return url.update_parameters({BACKUP_KEY: ",".join(backups)})


def _center_address(config: "RegistryConfig | MetadataReportConfig | ConfigCenterConfig") -> URL:
    """Resolve the address without putting credentials in query parameters or errors."""
    address = config.address
    if config.protocol and "://" not in address:
        address = f"{config.protocol}://{address}"
    try:
        url = _address_url(address)
    except ValueError as error:
        raise ValueError(f"address {error}") from None

    for key in ("protocol", "port", "username", "password"):
        supplied = getattr(config, key)
        if supplied is None:
            continue
        current = getattr(url, key)
        if current is not None and supplied != current:
            raise ValueError(f"address and {key} disagree")
        url = url.replace(**{key: supplied})
    if url.password is not None and not url.username:
        raise ValueError("address needs a username with a password")
    return url


def _url(_: object, attribute: "attrs.Attribute[str]", value: str) -> None:
    try:
        url = URL.parse(value)
    except ValueError as error:
        raise ValueError(f"{attribute.name} {error}") from None
    if url.host is None:
        raise ValueError(f"{attribute.name} needs a host, as in tri://127.0.0.1:50051")


def _service_path(_: object, attribute: "attrs.Attribute[str | None]", value: str | None) -> None:
    if value is None:
        return
    if any(part in ("", ".", "..") for part in value.strip("/").split("/")) or any(
        c.isspace() or c in "?#\\%" for c in value
    ):
        raise ValueError(f"{attribute.name} needs a service path without empty or relative segments or a query")


def _token(_: object, attribute: "attrs.Attribute[bool | str | None]", value: bool | str | None) -> None:
    if value == "":
        raise ValueError(f"{attribute.name} must not be empty; set it to false to require none")


_urls = validators.optional(
    validators.deep_iterable(validators.and_(validators.instance_of(str), _url), validators.instance_of(tuple))
)

# The URL parameters that the fields of services, references and methods become.
_GROUP = url_parameter(GROUP_KEY)
_VERSION = url_parameter(VERSION_KEY)
_TIMEOUT = url_parameter(TIMEOUT_KEY, to_milliseconds)
_RETRIES = url_parameter(RETRIES_KEY)
_WEIGHT = url_parameter(WEIGHT_KEY)
_WARMUP = url_parameter(WARMUP_KEY, to_milliseconds)
_TAG = url_parameter(TAG_KEY)
_CLUSTER = url_parameter(CLUSTER_KEY)
_LOADBALANCE = url_parameter(LOADBALANCE_KEY)
_STICKY = url_parameter(STICKY_KEY)
_CHECK = url_parameter(CHECK_KEY)
_SERVICE_FILTERS = url_parameter(SERVICE_FILTER_KEY, ",".join)
_REFERENCE_FILTERS = url_parameter(REFERENCE_FILTER_KEY, ",".join)
_ATTEMPT_FILTERS = url_parameter(ATTEMPT_FILTER_KEY, ",".join)
_ROUTERS = url_parameter(ROUTER_KEY, ",".join)
_TOKEN = url_parameter(TOKEN_KEY)
_ACCESSLOG = url_parameter(ACCESSLOG_KEY)
_EXECUTES = url_parameter(EXECUTES_KEY)
_TPS = url_parameter(TPS_KEY)
_TPS_INTERVAL = url_parameter(TPS_INTERVAL_KEY, to_milliseconds)
_DEPRECATED = url_parameter(DEPRECATED_KEY)
_ACTIVES = url_parameter(ACTIVES_KEY)
_SERIALIZATION = url_parameter(SERIALIZATION_KEY)
_PROTOCOL = url_parameter(PROTOCOL_KEY)
_PROVIDED_BY = url_parameter(PROVIDED_BY_KEY, ",".join)


# Classes run from leaves to the root: field annotations are evaluated when each
# class is created, and structure_config reads them as real types.
#
# Optional fields default to None, meaning "not set": a lower configuration
# layer or the enclosing section supplies the value. Effective defaults are
# applied where the configuration is used, so None never hides a lower layer.


@attrs.define(frozen=True, kw_only=True)
class ApplicationConfig:
    """Identify the application that provides or consumes services.

    Attributes:
        name: Application name, shown to registries and governance tools;
            required once a registry is defined, since registries group
            instances by it.
        export_concurrency: Number of services that can start concurrently, one by default.
        refer_concurrency: Number of references that can open concurrently, one by default.
        executor_management_mode: Share handler slots per service
            (``isolation``, the default) or per protocol and listening
            address (``default``).
        version: Application release, published as ``application.version``
            independently of the version of each service.
        owner: People responsible for the application, separated by commas.
        organization: Organization that owns the application.
        architecture: Architecture of the application, as its owners
            describe it, such as a business domain.
        environment: Environment the application runs in, such as
            ``develop``, ``test`` or ``product``.
        metadata_type: Where consumers read the metadata of this
            application's instances; ``None`` means ``local``.
        protocol: Fallback protocol for internal services without an exported protocol.
        metadata_service_protocol: Protocol of the local MetadataService.
            Defaults to tri when in use, otherwise dubbo.
        metadata_service_port: Port of the local MetadataService. Defaults
            to the port of the selected protocol.
        only_use_metadata_v2: Serve only MetadataServiceV2 over tri.
        register_mode: Default registration and discovery mode of every
            registry that does not specify its own.
        register_consumer: Register an instance even when this application
            only consumes services. Its local MetadataService supplies the
            instance address. No provider mappings are created.
        mapping_retry_interval: Seconds between retries of failed
            interface mappings at an optional metadata center.
        enable_empty_protection: Briefly keep the previous providers
            on an empty registry notification, off by default.
        enable_file_cache: Enable on-disk discovery snapshots. By default
            only centers naming a cache file use one. False disables all.
        file_cache_ttl: Seconds a cached snapshot may be used, 30 by default.
        parameters: Additional URL parameters shared by the application's
            services and references, below their own settings.
        advertised_host: Address that registries and the rules of others
            see for this application, when the address it listens on
            cannot be reached, as behind NAT or in a container; ``None``
            finds one. The ``DUBBO_IP_TO_REGISTRY`` environment variable
            sets it.
        advertised_port: Port registered in place of the one it listens on
            for each protocol whose ``advertised_port`` is not set; ``None``
            registers that one. The ``DUBBO_PORT_TO_REGISTRY`` environment
            variable sets it.
    """

    name: str | None = attrs.field(
        default=None, validator=validators.optional(validators.min_len(1)), metadata=url_parameter(APPLICATION_KEY)
    )
    export_concurrency: int | None = attrs.field(default=None, validator=positive)
    refer_concurrency: int | None = attrs.field(default=None, validator=positive)
    executor_management_mode: str | None = attrs.field(
        default=None,
        validator=validators.optional(validators.in_(("default", "isolation"))),
        metadata=url_parameter(EXECUTOR_MANAGEMENT_MODE_KEY),
    )
    version: str | None = attrs.field(default=None, metadata=url_parameter(APPLICATION_VERSION_KEY))
    owner: str | None = attrs.field(default=None, metadata=url_parameter(OWNER_KEY))
    organization: str | None = attrs.field(default=None, metadata=url_parameter(ORGANIZATION_KEY))
    architecture: str | None = attrs.field(default=None, metadata=url_parameter(ARCHITECTURE_KEY))
    environment: str | None = attrs.field(default=None, metadata=url_parameter(ENVIRONMENT_KEY))
    metadata_type: MetadataType | None = None
    protocol: str | None = attrs.field(default=None, validator=validators.optional(validators.in_(("tri", "dubbo"))))
    metadata_service_protocol: str | None = attrs.field(
        default=None, validator=validators.optional(validators.in_(("tri", "dubbo")))
    )
    metadata_service_port: int | None = attrs.field(
        default=None, validator=validators.optional([validators.ge(1), validators.le(65535)])
    )
    only_use_metadata_v2: bool | None = None
    register_mode: RegistryMode | None = None
    register_consumer: bool | None = None
    mapping_retry_interval: float | None = attrs.field(default=None, validator=positive)
    enable_empty_protection: bool | None = None
    enable_file_cache: bool | None = None
    file_cache_ttl: float | None = attrs.field(default=None, validator=positive)
    parameters: dict[str, str] = attrs.field(factory=dict, validator=string_map, metadata=url_nested())
    advertised_host: str | None = attrs.field(default=None, metadata=env_variable("DUBBO_IP_TO_REGISTRY"))
    advertised_port: int | None = attrs.field(
        default=None,
        validator=validators.optional([validators.ge(1), validators.le(65535)]),
        metadata=env_variable("DUBBO_PORT_TO_REGISTRY"),
    )

    def __attrs_post_init__(self) -> None:
        check_url_keys(self, self.parameters)
        if self.only_use_metadata_v2 and self.metadata_service_protocol == "dubbo":
            raise ValueError("only_use_metadata_v2 requires the tri protocol")


@attrs.define(frozen=True, kw_only=True)
class RegistryConfig:
    """Connect to one registry.

    Attributes:
        protocol: Scheme when the address supplies only hosts and ports.
        port: Port of the first host if absent from the address.
        username: User for the connection.
        password: Password for the connection, omitted from representations.
        client: Name of the transport client implementation to use.
        address: Registry URL; its scheme selects the registry implementation,
            as in ``zookeeper://127.0.0.1:2181``. A cluster lists further hosts
            after commas, as in ``zookeeper://zk1:2181,zk2:2181``. Query
            parameters reach the implementation.
        group: Keeps the data of the registry apart from that of others in
            the same cluster; in ZooKeeper, the root node of it, ``dubbo``
            by default.
        namespace: Nacos namespace ID that the data of the registry is in;
            ``None`` means ``public``. ZooKeeper ignores it.
        mode: How services register and providers are discovered. Defaults
            to ``application.register_mode``, else ``all``.
        check: Require this registry at startup. False lets registrations
            and subscriptions recover in the background. The reference
            check for available providers still applies.
        timeout: Seconds to connect to or access the registry.
        session: Seconds a ZooKeeper session can survive a lost connection.
        accepts: Protocols of services to register here. A list of only
            exclusions, such as ``("-dubbo",)``, accepts all others.
        dynamic: Use session-bound interface registrations by default.
            False makes them survive a lost session until explicitly removed.
        enable_empty_protection: Override the application default on empty
            notifications. Explicit removals and initial empty lists stand.
        empty_protection_timeout: Maximum seconds to hold the last nonempty
            notification, 30 by default. Another empty list does not extend it.
        file: Local SQLite file for this registry's discovery snapshots.
            Only used for recovery on failure of an optional center.
        simplified: Whether to register only the service and consumer
            parameters needed for discovery and calls.
        extra_keys: Additional service URL parameters to publish here.
        register: Whether the application registers its services and
            references with the registry; ``None`` means it does.
        subscribe: Whether references discover providers through the
            registry; ``None`` means they do.
        preferred: Whether a reference of several registries calls the
            providers of this one while it has any.
        cluster: Policy across sources on a multi-source reference. The
            last selected registry sets it, defaulting to ``zone-aware``.
        zone: Zone of the registry, which calls whose ``registry.zone``
            attachment names it go to first.
        weight: Share of the calls of a reference of several registries
            that go to this one, relative to the others; ``None`` means 100.
        parameters: Options for the implementation, such as ``session``, and
            for what is registered, such as ``simplified`` and
            ``extra-keys``, added to the URL query. They merge key by key
            across configuration layers, which a query string cannot.
        use_as_config_center: Whether the registry also serves as the
            configuration center when none is set; ``None`` lets the first
            registry whose kind can serve as one do so.
        use_as_metadata_center: Whether this registry may store mappings
            and remote metadata if no separate report is configured.
            Set to false to use a registry explicitly marked true instead.

    Raises:
        ValueError: The address has no scheme or host, or an empty host; or
            a parameter and a query parameter of the address, or either and
            a field that is set, set one key to different values.
    """

    address: str = attrs.field(repr=False)
    protocol: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    port: int | None = attrs.field(
        default=None, validator=validators.optional([validators.ge(1), validators.le(65535)])
    )
    username: str | None = None
    password: str | None = attrs.field(default=None, repr=False)
    client: str | None = attrs.field(default=None, metadata=url_parameter(CLIENT_KEY))
    group: str | None = attrs.field(default=None, metadata=url_parameter(GROUP_KEY))
    namespace: str | None = attrs.field(default=None, metadata=url_parameter(NAMESPACE_KEY))
    mode: RegistryMode | None = attrs.field(default=None, metadata=url_parameter(REGISTER_MODE_KEY))
    enable_empty_protection: bool | None = attrs.field(
        default=None, metadata=url_parameter(ENABLE_EMPTY_PROTECTION_KEY)
    )
    empty_protection_timeout: float | None = attrs.field(
        default=None, validator=positive, metadata=url_parameter(EMPTY_PROTECTION_TIMEOUT_KEY, to_milliseconds)
    )
    file: str | None = attrs.field(
        default=None, converter=converters.optional(os.fspath), metadata=url_parameter(FILE_KEY)
    )
    dynamic: bool | None = attrs.field(default=None, metadata=url_parameter(DYNAMIC_KEY))
    check: bool | None = attrs.field(default=None, metadata=_CHECK)
    timeout: float | None = attrs.field(default=None, validator=positive, metadata=_TIMEOUT)
    session: float | None = attrs.field(
        default=None, validator=positive, metadata=url_parameter(SESSION_KEY, to_milliseconds)
    )
    accepts: tuple[str, ...] | None = attrs.field(
        default=None, validator=names, metadata=url_parameter(ACCEPTS_KEY, ",".join)
    )
    simplified: bool | None = attrs.field(default=None, metadata=url_parameter(SIMPLIFIED_KEY))
    extra_keys: tuple[str, ...] | None = attrs.field(
        default=None, validator=names, metadata=url_parameter(EXTRA_KEYS_KEY, ",".join)
    )
    register: bool | None = attrs.field(default=None, metadata=url_parameter(REGISTER_KEY))
    subscribe: bool | None = attrs.field(default=None, metadata=url_parameter(SUBSCRIBE_KEY))
    preferred: bool | None = attrs.field(default=None, metadata=url_parameter(PREFERRED_KEY))
    cluster: str | None = attrs.field(default=None, metadata=_CLUSTER)
    zone: str | None = attrs.field(default=None, metadata=url_parameter(ZONE_KEY))
    weight: int | None = attrs.field(default=None, validator=non_negative, metadata=url_parameter(WEIGHT_KEY))
    parameters: dict[str, str] = attrs.field(factory=dict, validator=string_map, metadata=url_nested())
    use_as_config_center: bool | None = None
    use_as_metadata_center: bool | None = None

    def __attrs_post_init__(self) -> None:
        if self.accepts is not None and (
            not self.accepts or any(not item.removeprefix("-").strip() or "," in item for item in self.accepts)
        ):
            raise ValueError("accepts needs at least one protocol name, one per entry")
        # Each key appears once in the URL that to_url builds.
        check_address_keys(self, self.parameters, _center_address(self).parameters)

    def to_url(self) -> URL:
        """Return the URL of the registry, which creates its implementations and says how to use it.

        The address keeps its query parameters, and the fields that are set
        and ``parameters`` are added.
        """
        url = _center_address(self)
        return url.replace(parameters={**to_url_parameters(self), **url.parameters})


@attrs.define(frozen=True, kw_only=True)
class DubboProtocolConfig:
    """Tune a ``dubbo`` server.

    ``None`` leaves a value to the protocol. The settings become the URL
    parameters other languages read, such as ``payload`` and ``heartbeat``.

    Attributes:
        payload: Bytes of the largest request or response body; ``None``
            means 8 MiB.
        heartbeat: Seconds without reading, or without writing, before a
            consumer sends a heartbeat, which also sets
            ``heartbeat_timeout``; ``None`` means 60.
        heartbeat_timeout: Seconds without reading before a connection
            closes; at least two heartbeats, ``None`` means three.
        max_concurrent_calls: Calls the server runs at once; one more is
            refused. ``None`` means 200, and 0 any number.
    """

    payload: int | None = attrs.field(default=None, validator=positive, metadata=url_parameter(PAYLOAD_KEY))
    heartbeat: float | None = attrs.field(
        default=None, validator=positive, metadata=url_parameter(HEARTBEAT_KEY, to_milliseconds)
    )
    heartbeat_timeout: float | None = attrs.field(
        default=None, validator=positive, metadata=url_parameter(HEARTBEAT_TIMEOUT_KEY, to_milliseconds)
    )
    max_concurrent_calls: int | None = attrs.field(
        default=None, validator=non_negative, metadata=url_parameter(MAX_CONCURRENT_CALLS_KEY)
    )


@attrs.define(frozen=True, kw_only=True)
class ProtocolConfig:
    """Accept requests with one protocol.

    Attributes:
        name: Protocol name, such as ``tri``; it selects the implementation.
            ``None`` takes the key of the protocol in ``DubboConfig.protocols``,
            so that ``{"tri": ProtocolConfig(port=50051)}`` serves ``tri``.
        host: Address to listen on; ``None`` means ``0.0.0.0``, every IPv4
            interface.
        port: Port to listen on, 0 to let the operating system assign one, or
            ``None`` for the protocol's default: 50051 for ``tri``, 20880 for
            ``dubbo``.
        advertised_port: Port registered in place of the one it listens on,
            as behind NAT or a port mapping; ``None`` leaves it to
            ``application.advertised_port``.
        register: Whether to register services on this protocol by default.
        ssl_enabled: Enable TLS or opt this listener out of the
            application TLS settings. Defaults to the application.
        ext_protocol: Serve a Java interface over both tri and dubbo on
            this port. Name the second protocol, for example ``"dubbo"``
            on a tri server.
        preferred_protocol: Protocol to use for discovery on a shared
            port when the reference has no explicit protocol.
        accepts: Maximum TCP connections per listener, zero for no limit.
        payload: Dubbo request and response body limit in bytes.
        context_path: Path prefix of the services on this protocol,
            overriding the provider's prefix.
        prefer_serialization: Java object formats in preference order.
            The endpoint advertises the format it can actually serve.
        serialization: Default message format for services on this protocol.
        executor: Name of a shared pool of handler slots in this application.
        thread_pool_exhausted_listeners: Extensions notified on a full queue.
        threads: Concurrent handler slots. Handlers run as asynchronous
            tasks on the event loop. Unset leaves concurrency unlimited.
        queues: Waiting calls beyond the slots, zero by default. Set
            to -1 for an unbounded queue.
        accesslog: Whether to log calls served by this protocol by default.
        dubbo: Settings of a ``dubbo`` server.
        triple: Settings of a ``tri`` server.
        parameters: Further URL parameters, below those the settings here
            produce, as a protocol of another package reads them.

    A protocol ignores the settings of the others.

    Raises:
        ValueError: A parameter is one that a field sets.
    """

    name: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    host: str | None = None
    port: int | None = attrs.field(
        default=None, validator=validators.optional([validators.ge(0), validators.le(65535)])
    )
    advertised_port: int | None = attrs.field(
        default=None, validator=validators.optional([validators.ge(1), validators.le(65535)])
    )
    register: bool | None = attrs.field(default=None, metadata=url_parameter(REGISTER_KEY))
    ssl_enabled: bool | None = None
    ext_protocol: str | None = attrs.field(
        default=None,
        validator=validators.optional(validators.in_(("tri", "dubbo"))),
        metadata=url_parameter(EXT_PROTOCOL_KEY),
    )
    preferred_protocol: str | None = attrs.field(
        default=None,
        validator=validators.optional(validators.in_(("tri", "dubbo"))),
        metadata=url_parameter(PREFERRED_PROTOCOL_KEY),
    )
    buffer: int | None = attrs.field(default=None, validator=positive, metadata=url_parameter(BUFFER_KEY))
    keep_alive: bool | None = attrs.field(default=None, metadata=url_parameter(KEEP_ALIVE_KEY))
    accepts: int | None = attrs.field(default=None, validator=non_negative, metadata=url_parameter(ACCEPTS_KEY))
    payload: int | None = attrs.field(default=None, validator=positive, metadata=url_parameter(PAYLOAD_KEY))
    context_path: str | None = attrs.field(default=None, validator=_service_path)
    prefer_serialization: tuple[str, ...] | None = attrs.field(
        default=None, validator=names, metadata=url_parameter(PREFER_SERIALIZATION_KEY, ",".join)
    )
    serialization: str | None = attrs.field(default=None, metadata=_SERIALIZATION)
    executor: str | None = attrs.field(
        default=None, validator=validators.optional(validators.min_len(1)), metadata=url_parameter(EXECUTOR_KEY)
    )
    thread_pool_exhausted_listeners: tuple[str, ...] | None = attrs.field(
        default=None, validator=names, metadata=url_parameter(EXHAUSTED_LISTENERS_KEY, ",".join)
    )
    threads: int | None = attrs.field(default=None, validator=positive, metadata=url_parameter(THREADS_KEY))
    queues: int | None = attrs.field(
        default=None, validator=validators.optional(validators.ge(-1)), metadata=url_parameter(QUEUES_KEY)
    )
    accesslog: bool | None = attrs.field(default=None, metadata=_ACCESSLOG)
    dubbo: DubboProtocolConfig = attrs.field(factory=DubboProtocolConfig, metadata=url_nested())
    triple: TripleConfig = attrs.field(factory=TripleConfig, metadata=url_nested(TRIPLE_KEY))
    parameters: dict[str, str] = attrs.field(factory=dict, validator=string_map, metadata=url_nested())

    def __attrs_post_init__(self) -> None:
        if self.payload is not None and self.dubbo.payload not in (None, self.payload):
            raise ValueError("payload and dubbo.payload disagree")
        # Raw payload is also used by custom protocols. The nested Dubbo
        # setting has always taken precedence over this extra parameter.
        check_url_keys(self, {k: v for k, v in self.parameters.items() if k != PAYLOAD_KEY or self.payload is not None})


@attrs.define(frozen=True, kw_only=True)
class MetadataReportConfig:
    """Where application-level discovery stores the metadata of instances and the applications that provide each interface, when not in the registries.

    The metadata of instances is stored there when
    ``application.metadata_type`` is ``remote``.

    Attributes:
        protocol: Scheme when the address supplies only hosts and ports.
        port: Port of the first host if absent from the address.
        username: User for the connection.
        password: Password for the connection, omitted from representations.
        client: Name of the transport client implementation to use.
        address: Metadata report URL; its scheme selects the implementation,
            as in ``zookeeper://127.0.0.1:2181``. A cluster lists further
            hosts after commas. Query parameters reach the implementation.
        group: Keeps the data apart from that of others in the same cluster;
            ``None`` leaves it to the implementation.
        namespace: Nacos namespace ID that the data is in; ``None`` means
            ``public``. ZooKeeper ignores it.
        registry: Name of the registry that uses this report, all by default.
        file: Local SQLite file for snapshots of remote metadata, keyed
            by the application and exact revision.
        check: Require this metadata center at startup. False lets an
            unavailable report recover in the background.
        retry_times: Extra attempts to connect or write before failing
            each publication. Defaults to zero.
        retry_period: Seconds between these attempts, one by default.
        report_definition: Publish the provider's method signatures for
            Dubbo administration tools. Disabled by default.
        report_metadata: Also publish a copy of local metadata. Remote
            metadata is always published before registering the instance.
        sync_report: Wait for the additional copy before registration.
            By default the additional copy is published in the background.
        cycle_report: Periodically restore missing mappings and reported
            metadata of active instances. Off by default.
        cycle_report_interval: Seconds between reports, one day by default.
        timeout: Seconds per attempt to publish metadata. Also passed to
            the storage client. Each retry gets a fresh timeout.
        parameters: Options for the implementation, such as ``timeout``,
            added to the URL query. They merge key by key across
            configuration layers, which a query string cannot.

    Raises:
        ValueError: The address has no scheme or host, or an empty host; or
            a parameter and a query parameter of the address, or either and
            a field that is set, set one key to different values.
    """

    address: str = attrs.field(repr=False)
    protocol: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    port: int | None = attrs.field(
        default=None, validator=validators.optional([validators.ge(1), validators.le(65535)])
    )
    username: str | None = None
    password: str | None = attrs.field(default=None, repr=False)
    client: str | None = attrs.field(default=None, metadata=url_parameter(CLIENT_KEY))
    registry: str | None = None
    report_definition: bool | None = attrs.field(default=None, metadata=url_parameter(REPORT_DEFINITION_KEY))
    report_metadata: bool | None = attrs.field(default=None, metadata=url_parameter(REPORT_METADATA_KEY))
    sync_report: bool | None = attrs.field(default=None, metadata=url_parameter(SYNC_REPORT_KEY))
    cycle_report: bool | None = attrs.field(default=None, metadata=url_parameter(CYCLE_REPORT_KEY))
    cycle_report_interval: float | None = attrs.field(
        default=None, validator=positive, metadata=url_parameter(CYCLE_REPORT_INTERVAL_KEY, to_milliseconds)
    )
    file: str | None = attrs.field(
        default=None, converter=converters.optional(os.fspath), metadata=url_parameter(FILE_KEY)
    )
    check: bool | None = attrs.field(default=None, metadata=_CHECK)
    retry_times: int | None = attrs.field(default=None, validator=non_negative, metadata=url_parameter(RETRY_TIMES_KEY))
    retry_period: float | None = attrs.field(
        default=None, validator=positive, metadata=url_parameter(RETRY_PERIOD_KEY, to_milliseconds)
    )
    timeout: float | None = attrs.field(default=None, validator=positive, metadata=_TIMEOUT)
    group: str | None = attrs.field(default=None, metadata=url_parameter(GROUP_KEY))
    namespace: str | None = attrs.field(default=None, metadata=url_parameter(NAMESPACE_KEY))
    parameters: dict[str, str] = attrs.field(factory=dict, validator=string_map, metadata=url_nested())

    def __attrs_post_init__(self) -> None:
        # Each key appears once in the URL that to_url builds.
        check_address_keys(self, self.parameters, _center_address(self).parameters)

    def to_url(self) -> URL:
        """Return the URL of the metadata report, which creates its implementation.

        The address keeps its query parameters, and the fields that are set
        and ``parameters`` are added.
        """
        url = _center_address(self)
        return url.replace(parameters={**to_url_parameters(self), **url.parameters})


@attrs.define(frozen=True, kw_only=True)
class ConfigCenterConfig:
    """Read configuration from a configuration center at startup.

    The global entry and then the application's entry are read once. They
    rank above local files and below environment variables and code.

    Attributes:
        protocol: Scheme when the address supplies only hosts and ports.
        port: Port of the first host if absent from the address.
        username: User for the connection.
        password: Password for the connection, omitted from representations.
        client: Name of the transport client implementation to use.
        address: Configuration center URL; its scheme selects the
            implementation, as in ``zookeeper://127.0.0.1:2181``. A cluster
            lists further hosts after commas. Query parameters reach the
            implementation.
        namespace: Isolates the entries of one environment; ``None`` leaves
            it to the implementation, such as ``dubbo`` for ZooKeeper, whose
            entries are under ``/{namespace}/config``.
        group: Group of the entry; ``None`` means ``dubbo``.
        config_file: Key of the entry; ``None`` means ``dubbo.yaml``.
        app_config_file: Key in the group named after the application,
            read after the global entry. Defaults to ``config_file``.
            Only a locally configured application name selects this group.
        format: Name of the parser for the entry, such as ``yaml``; ``None``
            uses the suffix of ``config_file``.
        timeout: Seconds each operation of the implementation may take; must
            be positive; ``None`` means 30.
        check: Whether startup fails when the entry cannot be read; when
            false, startup continues without it. ``None`` means true.
        parameters: Options for the implementation, such as ``session``,
            added to the URL query. They merge key by key across
            configuration layers, which a query string cannot.

    Raises:
        ValueError: The address has no scheme or host, or an empty host; or
            a parameter and a query parameter of the address, or either and
            a field that is set, set one key to different values.
    """

    address: str = attrs.field(repr=False)
    protocol: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    port: int | None = attrs.field(
        default=None, validator=validators.optional([validators.ge(1), validators.le(65535)])
    )
    username: str | None = None
    password: str | None = attrs.field(default=None, repr=False)
    client: str | None = attrs.field(default=None, metadata=url_parameter(CLIENT_KEY))
    namespace: str | None = attrs.field(default=None, metadata=url_parameter(NAMESPACE_KEY))
    group: str | None = None
    config_file: str | None = None
    app_config_file: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    format: str | None = None
    timeout: float | None = attrs.field(
        default=None,
        validator=positive,
        metadata=url_parameter(TIMEOUT_KEY, to_milliseconds, default=DEFAULT_CONFIG_CENTER_TIMEOUT),
    )
    check: bool | None = None
    parameters: dict[str, str] = attrs.field(factory=dict, validator=string_map, metadata=url_nested())

    @classmethod
    def from_registry(cls, registry: RegistryConfig) -> Self:
        """Return the configuration center that ``registry`` also serves as.

        It has the address and the options of the registry; the group of the
        registry becomes its group, the namespace of the registry, else its
        group, its namespace, and a ``timeout`` option its timeout.

        Raises:
            ValueError: The ``timeout`` of the registry is not whole milliseconds.
        """
        url = _center_address(registry)
        parameters: dict[str, str] = {**url.parameters, **registry.parameters}
        if registry.client is not None:
            parameters[CLIENT_KEY] = registry.client
        if registry.session is not None:
            parameters[SESSION_KEY] = to_milliseconds(registry.session)
        timeout = parameters.pop(TIMEOUT_KEY, None)
        check = parameters.pop(CHECK_KEY, None)
        group = parameters.pop(GROUP_KEY, None) or registry.group
        namespace = parameters.pop(NAMESPACE_KEY, None) or registry.namespace
        return cls(
            address=url.replace(parameters={}).render_as_string(hide_secrets=False),
            namespace=namespace or group,
            group=group,
            timeout=registry.timeout if timeout is None else milliseconds(timeout),
            check=registry.check if check is None else boolean(check),
            parameters=parameters,
        )

    def __attrs_post_init__(self) -> None:
        # Each key appears once in the URL that to_url builds.
        check_address_keys(self, self.parameters, _center_address(self).parameters)

    def to_url(self) -> URL:
        """Return the URL that creates the implementation.

        The address keeps its query parameters, and the fields that become
        URL parameters, with their defaults when left as ``None`` and the
        address does not set them, and ``parameters`` are added.
        """
        url = _center_address(self)
        return url.replace(parameters={**to_url_parameters(self), **url.parameters})


@attrs.define(frozen=True, kw_only=True)
class MethodConfig:
    """Override call settings for one method.

    ``None`` inherits the value of the enclosing service or reference. A
    setting of the other side, such as ``retries`` of a service, does
    nothing.

    Attributes:
        content_type: Triple request media type. A call or method can override it.
        content_types: Triple media types accepted on this service, intersected with outer settings.
        validation: Name of a local filter that validates arguments.
        cache: Name of a local result cache filter. References also support
            "lru" for read-only unary calls with simple arguments.
        mock: A local filter to invoke instead of a remote call
            ("force:name") or after an unavailable result ("fail:name").
        timeout: Seconds a unary call may take before it fails; must be
            positive.
        return_response: Set to false to send one-way calls over Dubbo.
            Triple calls require a response.
        sent: For one-way Dubbo calls, wait for local write backpressure
            to clear after submitting the request.
        merger: Combine group results with the mergeable cluster.
        retries: Additional attempts after a failed call, for a reference.
        loadbalance: Name of the load balance that chooses the provider of
            each call of the method, for a reference.
        sticky: Whether each call of the method goes to the provider the
            call before went to while that one is available, for a reference.
        weight: Share of the calls of the method a provider takes among its
            providers, relative to their weights, for a service; must not
            be negative.
        executes: Calls of the method a provider serves at once, for a
            service; one more fails as unavailable. ``None`` and 0 serve
            any number.
        tps: Calls of the method a provider serves in each ``tps_interval``,
            counted apart from the other methods, for a service; one more
            fails as unavailable.
        tps_interval: Seconds of each window ``tps`` counts calls in, for a
            service.
        deprecated: Whether consumers log a warning the first time they
            call the method, for a service.
        actives: Calls of the method a consumer makes to one provider at
            once, for a reference; one more waits for one of them to end, up
            to its timeout, then fails as unavailable. ``None`` and 0 make
            any number.
        parameters: Extra method parameters, without the method prefix.
            Use the field for keys that have one.
        on_invoke: Name of the local callback before a reference call.
        on_return: Callback when a call returns or opens a stream.
        on_throw: Callback on failure after all attempts.
    """

    content_type: str | None = attrs.field(default=None, converter=converters.optional(media_type))
    content_types: tuple[str, ...] | None = attrs.field(default=None, converter=converters.optional(media_types))
    validation: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    cache: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    mock: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    timeout: float | None = attrs.field(default=None, validator=positive, metadata=_TIMEOUT)
    on_invoke: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    on_return: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    on_throw: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    return_response: bool | None = attrs.field(default=None, metadata=url_parameter(RETURN_KEY))
    sent: bool | None = attrs.field(default=None, metadata=url_parameter(SENT_KEY))
    merger: str | None = attrs.field(
        default=None, validator=validators.optional(validators.min_len(1)), metadata=url_parameter(MERGER_KEY)
    )
    retries: int | None = attrs.field(default=None, validator=non_negative, metadata=_RETRIES)
    loadbalance: str | None = attrs.field(default=None, metadata=_LOADBALANCE)
    sticky: bool | None = attrs.field(default=None, metadata=_STICKY)
    weight: int | None = attrs.field(default=None, validator=non_negative, metadata=_WEIGHT)
    executes: int | None = attrs.field(default=None, validator=non_negative, metadata=_EXECUTES)
    tps: int | None = attrs.field(default=None, validator=non_negative, metadata=_TPS)
    tps_interval: float | None = attrs.field(default=None, validator=positive, metadata=_TPS_INTERVAL)
    deprecated: bool | None = attrs.field(default=None, metadata=_DEPRECATED)
    actives: int | None = attrs.field(default=None, validator=non_negative, metadata=_ACTIVES)
    parameters: dict[str, str] = attrs.field(factory=dict, validator=string_map, metadata=url_nested())

    def __attrs_post_init__(self) -> None:
        check_url_keys(self, self.parameters)


@attrs.define(frozen=True, kw_only=True)
class ServiceConfig:
    """Override provider defaults for one exposed service.

    The implementation is registered in code and matched to this entry by
    the name it is exported with, its interface by default. ``None``
    inherits the provider value.

    Attributes:
        content_types: Triple media types accepted on this service, intersected with outer settings.
        group: Service group, part of the service identity.
        version: Service version, part of the service identity.
        validation: Name of a local filter that validates arguments.
        cache: Name of a local result cache filter. References also support
            "lru" for read-only unary calls with simple arguments.
        timeout: Seconds a unary call may take before it fails; must be
            positive. Registries publish it to consumers that set none.
        weight: Share of the calls the service takes among its providers,
            relative to their weights; must not be negative. ``None`` weighs 100.
        warmup: Seconds after a provider registers over which its weight
            rises to the full; ``None`` means 600.
        tag: Tag of the service, which calls asking for it go to first.
        prefer_serialization: Preferred Java object formats in order,
            followed by the explicit serialization as a fallback.
        serialization: Name of the format the messages of the service are
            encoded in, such as ``json`` over ``tri``; ``None`` means
            protobuf over ``tri`` and hessian2 over ``dubbo``.
        delay: Seconds after startup to wait before exposing the service.
            Zero exports during startup.
        scope: Serve remotely (the default), locally within this application,
            on both paths, or on neither with ``"none"``.
        export: Whether to serve this implementation, true by default.
        dynamic: Whether interface registrations depend on the provider's
            session. Overrides the provider and registry defaults.
        path: Service path below the context path. Defaults to the interface.
        use_java_package_as_path: Use the Java interface of a Triple
            contract as its default path when declared.
        register: Whether to publish the service to its registries.
            False keeps the service available for direct calls.
        payload: Limit in bytes for each Dubbo request and response body
            of this service, in addition to the listener's limit.
        owner: Owners of the service, overriding the application owner.
        registries: Names from ``DubboConfig.registries`` to register with.
        protocols: Names from ``DubboConfig.protocols`` to expose the service on.
        listeners: Lifecycle listeners for each bound service endpoint.
        filters: Names of the filters each call to the service runs
            through, the first outermost, after those its settings add.
        token: Secret that each call must attach, which registries publish
            to consumers; true makes a random one, false requires none.
        executor: Name of a shared pool of handler slots in this application.
        thread_pool_exhausted_listeners: Extensions notified on a full queue.
        threads: Concurrent handler slots. Handlers run as asynchronous
            tasks on the event loop. Unset leaves concurrency unlimited.
        queues: Waiting calls beyond the slots, zero by default. Set
            to -1 for an unbounded queue.
        accesslog: Whether each call is logged at INFO to the
            ``dubbo.accesslog`` logger.
        executes: Calls of each method served at once; one more fails as
            unavailable. ``None`` and 0 serve any number.
        tps: Calls served in each ``tps_interval``, counted over all methods
            but those that set their own; one more fails as unavailable.
            ``None`` and 0 serve any number.
        tps_interval: Seconds of each window ``tps`` counts calls in;
            ``None`` means 60.
        deprecated: Whether consumers log a warning the first time they
            call each method.
        parameters: Further URL parameters, below those the settings here
            produce.
        methods: Overrides keyed by method name.

    Raises:
        ValueError: A parameter is one that a field sets.
    """

    content_types: tuple[str, ...] | None = attrs.field(default=None, converter=converters.optional(media_types))
    auth: bool | None = attrs.field(default=None, metadata=url_parameter(AUTH_KEY))
    authenticator: str | None = attrs.field(
        default=None,
        validator=validators.optional(validators.in_(("basic", "accesskey"))),
        metadata=url_parameter(AUTHENTICATOR_KEY),
    )
    username: str | None = attrs.field(default=None, repr=False)
    password: str | None = attrs.field(default=None, repr=False)
    access_key_id: str | None = attrs.field(default=None, repr=False)
    secret_access_key: str | None = attrs.field(default=None, repr=False)
    layer: str | None = attrs.field(default=None, metadata=url_parameter(LAYER_KEY))
    group: str | None = attrs.field(default=None, metadata=_GROUP)
    version: str | None = attrs.field(default=None, metadata=_VERSION)
    validation: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    cache: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    timeout: float | None = attrs.field(default=None, validator=positive, metadata=_TIMEOUT)
    weight: int | None = attrs.field(default=None, validator=non_negative, metadata=_WEIGHT)
    warmup: float | None = attrs.field(default=None, validator=non_negative, metadata=_WARMUP)
    tag: str | None = attrs.field(default=None, metadata=_TAG)
    prefer_serialization: tuple[str, ...] | None = attrs.field(
        default=None, validator=names, metadata=url_parameter(PREFER_SERIALIZATION_KEY, ",".join)
    )
    serialization: str | None = attrs.field(default=None, metadata=_SERIALIZATION)
    registries: tuple[str, ...] | None = attrs.field(default=None, validator=names)
    document: str | None = attrs.field(default=None, metadata=url_parameter(DOCUMENT_KEY))
    scope: str | None = attrs.field(
        default=None, validator=validators.optional(validators.in_(("local", "remote", "both", "none")))
    )
    export: bool | None = None
    delay: float | None = attrs.field(default=None, validator=non_negative)
    dynamic: bool | None = attrs.field(default=None, metadata=url_parameter(DYNAMIC_KEY))
    payload: int | None = attrs.field(default=None, validator=positive)
    provider: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    path: str | None = attrs.field(default=None, validator=_service_path)
    use_java_package_as_path: bool | None = None
    register: bool | None = attrs.field(default=None, metadata=url_parameter(REGISTER_KEY))
    owner: str | None = attrs.field(default=None, metadata=url_parameter(OWNER_KEY))
    protocols: tuple[str, ...] | None = attrs.field(default=None, validator=names)
    listeners: tuple[str, ...] | None = attrs.field(
        default=None, validator=names, metadata=url_parameter(EXPORTER_LISTENER_KEY, ",".join)
    )
    filters: tuple[str, ...] | None = attrs.field(default=None, validator=names, metadata=_SERVICE_FILTERS)
    token: bool | str | None = attrs.field(default=None, validator=_token, metadata=_TOKEN)
    executor: str | None = attrs.field(
        default=None, validator=validators.optional(validators.min_len(1)), metadata=url_parameter(EXECUTOR_KEY)
    )
    thread_pool_exhausted_listeners: tuple[str, ...] | None = attrs.field(
        default=None, validator=names, metadata=url_parameter(EXHAUSTED_LISTENERS_KEY, ",".join)
    )
    threads: int | None = attrs.field(default=None, validator=positive, metadata=url_parameter(THREADS_KEY))
    queues: int | None = attrs.field(
        default=None, validator=validators.optional(validators.ge(-1)), metadata=url_parameter(QUEUES_KEY)
    )
    accesslog: bool | None = attrs.field(default=None, metadata=_ACCESSLOG)
    executes: int | None = attrs.field(default=None, validator=non_negative, metadata=_EXECUTES)
    tps: int | None = attrs.field(default=None, validator=non_negative, metadata=_TPS)
    tps_interval: float | None = attrs.field(default=None, validator=positive, metadata=_TPS_INTERVAL)
    deprecated: bool | None = attrs.field(default=None, metadata=_DEPRECATED)
    parameters: dict[str, str] = attrs.field(factory=dict, validator=string_map, metadata=url_nested())
    methods: dict[str, MethodConfig] = attrs.field(factory=dict, metadata=url_nested())

    def __attrs_post_init__(self) -> None:
        check_url_keys(self, self.parameters)


@attrs.define(frozen=True, kw_only=True)
class ReferenceConfig:
    """Override consumer defaults for one referenced service.

    The reference is made in code and matched to this entry by the name it
    is referred to with, the interface of its service by default. ``None``
    inherits the consumer value.

    Attributes:
        content_type: Triple request media type. A call or method can override it.
        http_version: HTTP version for Triple calls. Only unary HTTP formats allow "1.1".
        urls: Addresses of the providers to call directly instead of
            discovering them, as in ``tri://10.0.0.5:50051``; the scheme of
            each selects its protocol. A URL without a path calls the service
            by its name. Query parameters reach the protocol, below those the
            settings here produce. A reference with urls also calls the
            providers of the registries it sets itself, but not those of the
            consumer's.
        url_merge_processor: Override the consumer URL merge extension.
        owner: Owners of this reference, overriding the consumer default.
        protocol: Restrict direct and discovered providers to this protocol,
            such as ``tri``. Commas separate alternatives. By default all
            installed protocols are eligible, as with ``*``. A ``protocol`` parameter is
            also accepted if it agrees with this field.
        group: Group of the service to call.
        version: Version of the service to call.
        validation: Name of a local filter that validates arguments.
        cache: Name of a local result cache filter. References also support
            "lru" for read-only unary calls with simple arguments.
        mock: A local filter to invoke instead of a remote call
            ("force:name") or after an unavailable result ("fail:name").
        timeout: Seconds a unary call may take before it fails; must be
            positive. ``None`` takes the provider's, else 1.
        return_response: Set to false to send one-way calls over Dubbo.
            Triple calls require a response.
        sent: For one-way Dubbo calls, wait for local write backpressure
            to clear after submitting the request.
        merger: With the mergeable cluster, combine group results using
            the default collection merger ("true") or a named extension.
        retries: Further attempts, on providers not tried yet first, after an
            attempt fails with ``UNAVAILABLE``, as when none can take it;
            ``None`` means 2.
        ssl_enabled: Enable TLS for this client or opt it out of application TLS.
        scope: Use ``"local"`` for unary calls within this application with
            no network or discovery. The default is ``"remote"``.
        init: Set to false to subscribe and check on the first call.
        connections: Dedicated connections per provider for this reference.
            Zero or unset shares connections with other references.
        share_connections: Size of the shared pool, one by default. Calls
            rotate across the available connections of the pool.
        lazy: Connect to a discovered provider only on demand. Discovery
            and its startup check still run when the reference opens.
        connect_timeout: Seconds to allow a connection attempt. A
            protocol-specific setting takes precedence.
        reconnect: Whether to reconnect in the background after a loss.
        reconnect_interval: Seconds between attempts instead of backoff.
        forks: Providers called in parallel by the forking cluster. Zero
            or a negative value calls all of them.
        cluster: Name of the cluster that makes each call through the
            providers; ``None`` means ``failover``, which makes the retries.
        loadbalance: Name of the load balance that chooses the provider of
            each call; ``None`` chooses at random by weight.
        sticky: Whether each call goes to the provider the call before went
            to while that one is available, the load balance choosing only
            when it is not; ``None`` means false.
        check: Whether startup fails with `RpcError` ``UNAVAILABLE`` when no
            provider is connected within the consumer's startup timeout;
            ``None`` means true.
        tag: Tag of the providers that calls go to first, when a call does
            not ask for one itself.
        serialization: Name of the format the messages of the calls are
            encoded in, such as ``json`` over ``tri``; ``None`` means
            protobuf over ``tri`` and hessian2 over ``dubbo``.
        registries: Names from ``DubboConfig.registries`` to discover providers
            in, besides those ``urls`` names.
        mesh_enable: Address a single Kubernetes Service over Triple.
        provider_namespace: Service namespace, defaulting to POD_NAMESPACE or default.
        provider_port: Mesh Service port, 80 by default.
        unload_cluster_related: Let the proxy handle retries and routing for the single mesh URL.
        provided_by: Names of the applications that provide the service, for
            registries in ``instance`` or ``all`` mode; ``None`` looks
            them up in the registry.
        triple: Settings of calls over ``tri``; ``None`` fields take the consumer's.
        listeners: Lifecycle listeners for each provider invoker.
        filters: Names of the filters each call runs through, the first
            outermost, once per call whatever the retries.
        attempt_filters: Names of the filters each attempt of a call runs
            through, the first outermost, on the provider it goes to, after
            those the settings add.
        routers: Names of the routers that narrow the providers of each
            call, in order; ``None`` takes the consumer's.
        actives: Calls of each method made to one provider at once; one
            more waits for one of them to end, up to its timeout, then fails
            as unavailable. ``None`` and 0 make any number.
        parameters: Further URL parameters, below those the settings here
            produce.
        methods: Overrides keyed by method name.

    Raises:
        ValueError: A parameter is one that a field sets.
    """

    content_type: str | None = attrs.field(default=None, converter=converters.optional(media_type))
    http_version: str | None = attrs.field(default=None, validator=validators.optional(validators.in_(("1.1", "2"))))
    urls: tuple[str, ...] | None = attrs.field(default=None, validator=_urls)
    url_merge_processor: str | None = attrs.field(
        default=None,
        validator=validators.optional(validators.min_len(1)),
        metadata=url_parameter(URL_MERGE_PROCESSOR_KEY),
    )
    owner: str | None = attrs.field(default=None, metadata=url_parameter(OWNER_KEY))
    protocol: str | None = attrs.field(
        default=None, validator=validators.optional(validators.instance_of(str)), metadata=_PROTOCOL
    )
    auth: bool | None = attrs.field(default=None, metadata=url_parameter(AUTH_KEY))
    authenticator: str | None = attrs.field(
        default=None,
        validator=validators.optional(validators.in_(("basic", "accesskey"))),
        metadata=url_parameter(AUTHENTICATOR_KEY),
    )
    username: str | None = attrs.field(default=None, repr=False)
    password: str | None = attrs.field(default=None, repr=False)
    access_key_id: str | None = attrs.field(default=None, repr=False)
    secret_access_key: str | None = attrs.field(default=None, repr=False)
    layer: str | None = attrs.field(default=None, metadata=url_parameter(LAYER_KEY))
    group: str | None = attrs.field(default=None, metadata=_GROUP)
    version: str | None = attrs.field(default=None, metadata=_VERSION)
    validation: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    cache: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    mock: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    timeout: float | None = attrs.field(default=None, validator=positive, metadata=_TIMEOUT)
    return_response: bool | None = attrs.field(default=None, metadata=url_parameter(RETURN_KEY))
    sent: bool | None = attrs.field(default=None, metadata=url_parameter(SENT_KEY))
    merger: str | None = attrs.field(
        default=None, validator=validators.optional(validators.min_len(1)), metadata=url_parameter(MERGER_KEY)
    )
    retries: int | None = attrs.field(default=None, validator=non_negative, metadata=_RETRIES)
    ssl_enabled: bool | None = None
    scope: str | None = attrs.field(default=None, validator=validators.optional(validators.in_(("local", "remote"))))
    init: bool | None = None
    connections: int | None = attrs.field(default=None, validator=non_negative, metadata=url_parameter(CONNECTIONS_KEY))
    share_connections: int | None = attrs.field(
        default=None, validator=positive, metadata=url_parameter(SHARE_CONNECTIONS_KEY)
    )
    lazy: bool | None = attrs.field(default=None, metadata=url_parameter(LAZY_KEY))
    connect_timeout: float | None = attrs.field(
        default=None, validator=positive, metadata=url_parameter(CONNECT_TIMEOUT_KEY, to_milliseconds)
    )
    reconnect: bool | None = attrs.field(default=None, metadata=url_parameter(RECONNECT_KEY))
    reconnect_interval: float | None = attrs.field(
        default=None, validator=positive, metadata=url_parameter(RECONNECT_INTERVAL_KEY, to_milliseconds)
    )
    forks: int | None = attrs.field(default=None, metadata=url_parameter(FORKS_KEY))
    cluster: str | None = attrs.field(default=None, metadata=_CLUSTER)
    loadbalance: str | None = attrs.field(default=None, metadata=_LOADBALANCE)
    sticky: bool | None = attrs.field(default=None, metadata=_STICKY)
    check: bool | None = attrs.field(default=None, metadata=_CHECK)
    tag: str | None = attrs.field(default=None, metadata=_TAG)
    serialization: str | None = attrs.field(default=None, metadata=_SERIALIZATION)
    registries: tuple[str, ...] | None = attrs.field(default=None, validator=names)
    mesh_enable: bool | None = attrs.field(default=None, metadata=url_parameter(MESH_ENABLE_KEY))
    provider_namespace: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    provider_port: int | None = attrs.field(
        default=None, validator=validators.optional([validators.ge(1), validators.le(65535)])
    )
    unload_cluster_related: bool | None = attrs.field(default=None, metadata=url_parameter(UNLOAD_CLUSTER_RELATED_KEY))
    provided_by: tuple[str, ...] | None = attrs.field(default=None, validator=names, metadata=_PROVIDED_BY)
    triple: TripleConfig = attrs.field(factory=TripleConfig, metadata=url_nested(TRIPLE_KEY))
    listeners: tuple[str, ...] | None = attrs.field(
        default=None, validator=names, metadata=url_parameter(INVOKER_LISTENER_KEY, ",".join)
    )
    filters: tuple[str, ...] | None = attrs.field(default=None, validator=names, metadata=_REFERENCE_FILTERS)
    attempt_filters: tuple[str, ...] | None = attrs.field(default=None, validator=names, metadata=_ATTEMPT_FILTERS)
    routers: tuple[str, ...] | None = attrs.field(default=None, validator=names, metadata=_ROUTERS)
    actives: int | None = attrs.field(default=None, validator=non_negative, metadata=_ACTIVES)
    parameters: dict[str, str] = attrs.field(factory=dict, validator=string_map, metadata=url_nested())
    methods: dict[str, MethodConfig] = attrs.field(factory=dict, metadata=url_nested())

    def __attrs_post_init__(self) -> None:
        _check_reference_parameters(self)


@attrs.define(frozen=True, kw_only=True)
class ProviderConfig:
    """Defaults for every exposed service, with per-service overrides.

    Attributes:
        content_types: Triple media types accepted on this service, intersected with outer settings.
        delay: Seconds after startup to wait before exposing the service.
            Zero exports during startup.
        scope: Serve remotely (the default), locally within this application,
            on both paths, or on neither with ``"none"``.
        export: Whether to serve configured services by default.
        dynamic: Default for session-bound interface registrations,
            overriding the registry's setting.
        accepts: Maximum TCP connections per listener, zero for no limit.
        payload: Dubbo request and response body limit in bytes.
        context_path: Default path prefix of the services.
        use_java_package_as_path: Use the Java interface of Triple
            contracts as their default path when declared.
        register: Whether to publish served services by default.
        owner: Default service owners, overriding the application owner.
        methods: Defaults for matching method names on each service.
            A service overrides them field by field.
        deprecated: Whether consumers should warn when using these services.
        group: Service group, part of the service identity.
        version: Service version, part of the service identity.
        validation: Name of a local filter that validates arguments.
        cache: Name of a local result cache filter. References also support
            "lru" for read-only unary calls with simple arguments.
        timeout: Seconds a unary call may take before it fails; must be
            positive. Registries publish it to consumers that set none.
        weight: Share of the calls each service takes among its providers,
            relative to their weights; must not be negative. ``None`` weighs 100.
        warmup: Seconds after a provider registers over which its weight
            rises to the full; ``None`` means 600.
        tag: Tag of the services, which calls asking for it go to first.
        prefer_serialization: Preferred Java object formats in order,
            followed by the explicit serialization as a fallback.
        serialization: Name of the format the messages of the services are
            encoded in, such as ``json`` over ``tri``; ``None`` means
            protobuf over ``tri`` and hessian2 over ``dubbo``.
        registries: Names from ``DubboConfig.registries`` to register with;
            ``None`` uses all of them.
        protocols: Names from ``DubboConfig.protocols`` to expose services on;
            ``None`` uses all of them.
        listeners: Lifecycle listeners for each bound service endpoint.
        filters: Names of the filters each call to a service runs through,
            the first outermost, after those its settings add; ``None`` runs
            no others.
        token: Secret that each call must attach, which registries publish
            to consumers; true makes a random one, false requires none.
        executor: Name of a shared pool of handler slots in this application.
        thread_pool_exhausted_listeners: Extensions notified on a full queue.
        threads: Concurrent handler slots. Handlers run as asynchronous
            tasks on the event loop. Unset leaves concurrency unlimited.
        queues: Waiting calls beyond the slots, zero by default. Set
            to -1 for an unbounded queue.
        accesslog: Whether each call is logged at INFO to the
            ``dubbo.accesslog`` logger.
        executes: Calls of each method served at once; one more fails as
            unavailable. ``None`` and 0 serve any number.
        tps: Calls served in each ``tps_interval``, counted over all methods
            but those that set their own; one more fails as unavailable.
            ``None`` and 0 serve any number.
        tps_interval: Seconds of each window ``tps`` counts calls in;
            ``None`` means 60.
        parameters: Further URL parameters, below those the settings here
            produce.
        services: Overrides keyed by the name each service is exported
            with, its interface by default.

    Raises:
        ValueError: A parameter is one that a field sets.
    """

    content_types: tuple[str, ...] | None = attrs.field(default=None, converter=converters.optional(media_types))
    auth: bool | None = attrs.field(default=None, metadata=url_parameter(AUTH_KEY))
    authenticator: str | None = attrs.field(
        default=None,
        validator=validators.optional(validators.in_(("basic", "accesskey"))),
        metadata=url_parameter(AUTHENTICATOR_KEY),
    )
    username: str | None = attrs.field(default=None, repr=False)
    password: str | None = attrs.field(default=None, repr=False)
    access_key_id: str | None = attrs.field(default=None, repr=False)
    secret_access_key: str | None = attrs.field(default=None, repr=False)
    layer: str | None = attrs.field(default=None, metadata=url_parameter(LAYER_KEY))
    group: str | None = attrs.field(default=None, metadata=_GROUP)
    version: str | None = attrs.field(default=None, metadata=_VERSION)
    validation: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    cache: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    timeout: float | None = attrs.field(default=None, validator=positive, metadata=_TIMEOUT)
    weight: int | None = attrs.field(default=None, validator=non_negative, metadata=_WEIGHT)
    warmup: float | None = attrs.field(default=None, validator=non_negative, metadata=_WARMUP)
    tag: str | None = attrs.field(default=None, metadata=_TAG)
    prefer_serialization: tuple[str, ...] | None = attrs.field(
        default=None, validator=names, metadata=url_parameter(PREFER_SERIALIZATION_KEY, ",".join)
    )
    serialization: str | None = attrs.field(default=None, metadata=_SERIALIZATION)
    registries: tuple[str, ...] | None = attrs.field(default=None, validator=names)
    document: str | None = attrs.field(default=None, metadata=url_parameter(DOCUMENT_KEY))
    scope: str | None = attrs.field(
        default=None, validator=validators.optional(validators.in_(("local", "remote", "both", "none")))
    )
    export: bool | None = None
    delay: float | None = attrs.field(default=None, validator=non_negative)
    dynamic: bool | None = attrs.field(default=None, metadata=url_parameter(DYNAMIC_KEY))
    buffer: int | None = attrs.field(default=None, validator=positive, metadata=url_parameter(BUFFER_KEY))
    keep_alive: bool | None = attrs.field(default=None, metadata=url_parameter(KEEP_ALIVE_KEY))
    accepts: int | None = attrs.field(default=None, validator=non_negative, metadata=url_parameter(ACCEPTS_KEY))
    payload: int | None = attrs.field(default=None, validator=positive, metadata=url_parameter(PAYLOAD_KEY))
    context_path: str | None = attrs.field(default=None, validator=_service_path)
    use_java_package_as_path: bool | None = None
    register: bool | None = attrs.field(default=None, metadata=url_parameter(REGISTER_KEY))
    owner: str | None = attrs.field(default=None, metadata=url_parameter(OWNER_KEY))
    protocols: tuple[str, ...] | None = attrs.field(default=None, validator=names)
    listeners: tuple[str, ...] | None = attrs.field(
        default=None, validator=names, metadata=url_parameter(EXPORTER_LISTENER_KEY, ",".join)
    )
    filters: tuple[str, ...] | None = attrs.field(default=None, validator=names, metadata=_SERVICE_FILTERS)
    token: bool | str | None = attrs.field(default=None, validator=_token, metadata=_TOKEN)
    executor: str | None = attrs.field(
        default=None, validator=validators.optional(validators.min_len(1)), metadata=url_parameter(EXECUTOR_KEY)
    )
    thread_pool_exhausted_listeners: tuple[str, ...] | None = attrs.field(
        default=None, validator=names, metadata=url_parameter(EXHAUSTED_LISTENERS_KEY, ",".join)
    )
    threads: int | None = attrs.field(default=None, validator=positive, metadata=url_parameter(THREADS_KEY))
    queues: int | None = attrs.field(
        default=None, validator=validators.optional(validators.ge(-1)), metadata=url_parameter(QUEUES_KEY)
    )
    accesslog: bool | None = attrs.field(default=None, metadata=_ACCESSLOG)
    executes: int | None = attrs.field(default=None, validator=non_negative, metadata=_EXECUTES)
    tps: int | None = attrs.field(default=None, validator=non_negative, metadata=_TPS)
    tps_interval: float | None = attrs.field(default=None, validator=positive, metadata=_TPS_INTERVAL)
    parameters: dict[str, str] = attrs.field(factory=dict, validator=string_map, metadata=url_nested())
    deprecated: bool | None = attrs.field(default=None, metadata=_DEPRECATED)
    methods: dict[str, MethodConfig] = attrs.field(factory=dict, metadata=url_nested())
    services: dict[str, ServiceConfig] = attrs.field(factory=dict)

    def __attrs_post_init__(self) -> None:
        check_url_keys(self, self.parameters)


@attrs.define(frozen=True, kw_only=True)
class ConsumerConfig:
    """Defaults for every referenced service, with per-reference overrides.

    Attributes:
        content_type: Triple request media type. A call or method can override it.
        http_version: HTTP version for Triple calls. Only unary HTTP formats allow "1.1".
        url_merge_processor: Name of the local extension that merges the
            parameters of a provider and a reference before a call.
        owner: Default reference owners, overriding the application owner.
        protocol: Comma-separated protocols allowed by default. A reference
            may select its own or use ``*`` to allow every installed protocol.
        mesh_enable: Address a single Kubernetes Service over Triple.
        provider_namespace: Service namespace, defaulting to POD_NAMESPACE or default.
        provider_port: Mesh Service port, 80 by default.
        unload_cluster_related: Let the proxy handle retries and routing for the single mesh URL.
        provided_by: Applications to discover by instance when the
            reference does not select its own.
        methods: Defaults by method name for references that have that
            method. A reference overrides them field by field.
        check_reference_timeout: Seconds to wait at startup for all checked
            references to become available, 3 by default. Zero checks once.
        group: Group of the services to call.
        version: Version of the services to call.
        validation: Name of a local filter that validates arguments.
        cache: Name of a local result cache filter. References also support
            "lru" for read-only unary calls with simple arguments.
        mock: A local filter to invoke instead of a remote call
            ("force:name") or after an unavailable result ("fail:name").
        timeout: Seconds a unary call may take before it fails; must be
            positive. ``None`` takes the provider's, else 1.
        return_response: Set to false to send one-way calls over Dubbo.
            Triple calls require a response.
        sent: For one-way Dubbo calls, wait for local write backpressure
            to clear after submitting the request.
        merger: With the mergeable cluster, combine group results using
            the default collection merger ("true") or a named extension.
        retries: Further attempts, on providers not tried yet first, after an
            attempt fails with ``UNAVAILABLE``, as when none can take it;
            ``None`` means 2.
        ssl_enabled: Enable TLS for this client or opt it out of application TLS.
        scope: Use ``"local"`` for unary calls within this application with
            no network or discovery. The default is ``"remote"``.
        init: Set to false to subscribe and check on the first call.
        connections: Dedicated connections per provider for this reference.
            Zero or unset shares connections with other references.
        share_connections: Size of the shared pool, one by default. Calls
            rotate across the available connections of the pool.
        lazy: Connect to a discovered provider only on demand. Discovery
            and its startup check still run when the reference opens.
        connect_timeout: Seconds to allow a connection attempt. A
            protocol-specific setting takes precedence.
        reconnect: Whether to reconnect in the background after a loss.
        reconnect_interval: Seconds between attempts instead of backoff.
        forks: Providers called in parallel by the forking cluster. Zero
            or a negative value calls all of them.
        cluster: Name of the cluster that makes each call through the
            providers; ``None`` means ``failover``, which makes the retries.
        loadbalance: Name of the load balance that chooses the provider of
            each call; ``None`` chooses at random by weight.
        sticky: Whether each call goes to the provider the call before went
            to while that one is available, the load balance choosing only
            when it is not; ``None`` means false.
        check: Whether startup fails with `RpcError` ``UNAVAILABLE`` when no
            provider is connected within ``check_reference_timeout`` seconds;
            ``None`` means true.
        tag: Tag of the providers that calls go to first, when a call does
            not ask for one itself.
        serialization: Name of the format the messages of the calls are
            encoded in, such as ``json`` over ``tri``; ``None`` means
            protobuf over ``tri`` and hessian2 over ``dubbo``.
        registries: Names from ``DubboConfig.registries`` to discover providers
            in; ``None`` uses all of them. References that set ``urls`` use none.
        triple: Settings of calls over ``tri``.
        listeners: Lifecycle listeners for each provider invoker.
        filters: Names of the filters each call runs through, the first
            outermost, once per call whatever the retries; ``None`` runs none.
        attempt_filters: Names of the filters each attempt of a call runs
            through, the first outermost, on the provider it goes to, after
            those the settings add; ``None`` runs no others.
        routers: Names of the routers that narrow the providers of each
            call, in order; ``None`` runs ``tag``, then ``condition``.
        actives: Calls of each method made to one provider at once; one
            more waits for one of them to end, up to its timeout, then fails
            as unavailable. ``None`` and 0 make any number.
        parameters: Further URL parameters, below those the settings here
            produce.
        references: Overrides keyed by the name each reference is made
            with, the interface of its service by default.

    Raises:
        ValueError: A parameter is one that a field sets.
    """

    content_type: str | None = attrs.field(default=None, converter=converters.optional(media_type))
    http_version: str | None = attrs.field(default=None, validator=validators.optional(validators.in_(("1.1", "2"))))
    url_merge_processor: str | None = attrs.field(
        default=None,
        validator=validators.optional(validators.min_len(1)),
        metadata=url_parameter(URL_MERGE_PROCESSOR_KEY),
    )
    owner: str | None = attrs.field(default=None, metadata=url_parameter(OWNER_KEY))
    protocol: str | None = attrs.field(
        default=None, validator=validators.optional(validators.instance_of(str)), metadata=_PROTOCOL
    )
    mesh_enable: bool | None = attrs.field(default=None, metadata=url_parameter(MESH_ENABLE_KEY))
    provider_namespace: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    provider_port: int | None = attrs.field(
        default=None, validator=validators.optional([validators.ge(1), validators.le(65535)])
    )
    unload_cluster_related: bool | None = attrs.field(default=None, metadata=url_parameter(UNLOAD_CLUSTER_RELATED_KEY))
    provided_by: tuple[str, ...] | None = attrs.field(default=None, validator=names, metadata=_PROVIDED_BY)
    check_reference_timeout: float | None = attrs.field(default=None, validator=non_negative)
    threads: int | None = attrs.field(default=None, validator=positive, metadata=url_parameter(THREADS_KEY))
    queues: int | None = attrs.field(
        default=None, validator=validators.optional(validators.ge(-1)), metadata=url_parameter(QUEUES_KEY)
    )
    auth: bool | None = attrs.field(default=None, metadata=url_parameter(AUTH_KEY))
    authenticator: str | None = attrs.field(
        default=None,
        validator=validators.optional(validators.in_(("basic", "accesskey"))),
        metadata=url_parameter(AUTHENTICATOR_KEY),
    )
    username: str | None = attrs.field(default=None, repr=False)
    password: str | None = attrs.field(default=None, repr=False)
    access_key_id: str | None = attrs.field(default=None, repr=False)
    secret_access_key: str | None = attrs.field(default=None, repr=False)
    layer: str | None = attrs.field(default=None, metadata=url_parameter(LAYER_KEY))
    group: str | None = attrs.field(default=None, metadata=_GROUP)
    version: str | None = attrs.field(default=None, metadata=_VERSION)
    validation: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    cache: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    mock: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    timeout: float | None = attrs.field(default=None, validator=positive, metadata=_TIMEOUT)
    return_response: bool | None = attrs.field(default=None, metadata=url_parameter(RETURN_KEY))
    sent: bool | None = attrs.field(default=None, metadata=url_parameter(SENT_KEY))
    merger: str | None = attrs.field(
        default=None, validator=validators.optional(validators.min_len(1)), metadata=url_parameter(MERGER_KEY)
    )
    retries: int | None = attrs.field(default=None, validator=non_negative, metadata=_RETRIES)
    ssl_enabled: bool | None = None
    scope: str | None = attrs.field(default=None, validator=validators.optional(validators.in_(("local", "remote"))))
    init: bool | None = None
    connections: int | None = attrs.field(default=None, validator=non_negative, metadata=url_parameter(CONNECTIONS_KEY))
    share_connections: int | None = attrs.field(
        default=None, validator=positive, metadata=url_parameter(SHARE_CONNECTIONS_KEY)
    )
    lazy: bool | None = attrs.field(default=None, metadata=url_parameter(LAZY_KEY))
    connect_timeout: float | None = attrs.field(
        default=None, validator=positive, metadata=url_parameter(CONNECT_TIMEOUT_KEY, to_milliseconds)
    )
    reconnect: bool | None = attrs.field(default=None, metadata=url_parameter(RECONNECT_KEY))
    reconnect_interval: float | None = attrs.field(
        default=None, validator=positive, metadata=url_parameter(RECONNECT_INTERVAL_KEY, to_milliseconds)
    )
    forks: int | None = attrs.field(default=None, metadata=url_parameter(FORKS_KEY))
    cluster: str | None = attrs.field(default=None, metadata=_CLUSTER)
    loadbalance: str | None = attrs.field(default=None, metadata=_LOADBALANCE)
    sticky: bool | None = attrs.field(default=None, metadata=_STICKY)
    check: bool | None = attrs.field(default=None, metadata=_CHECK)
    tag: str | None = attrs.field(default=None, metadata=_TAG)
    serialization: str | None = attrs.field(default=None, metadata=_SERIALIZATION)
    registries: tuple[str, ...] | None = attrs.field(default=None, validator=names)
    triple: TripleConfig = attrs.field(factory=TripleConfig, metadata=url_nested(TRIPLE_KEY))
    listeners: tuple[str, ...] | None = attrs.field(
        default=None, validator=names, metadata=url_parameter(INVOKER_LISTENER_KEY, ",".join)
    )
    filters: tuple[str, ...] | None = attrs.field(default=None, validator=names, metadata=_REFERENCE_FILTERS)
    attempt_filters: tuple[str, ...] | None = attrs.field(default=None, validator=names, metadata=_ATTEMPT_FILTERS)
    routers: tuple[str, ...] | None = attrs.field(default=None, validator=names, metadata=_ROUTERS)
    actives: int | None = attrs.field(default=None, validator=non_negative, metadata=_ACTIVES)
    parameters: dict[str, str] = attrs.field(factory=dict, validator=string_map, metadata=url_nested())
    methods: dict[str, MethodConfig] = attrs.field(factory=dict, metadata=url_nested())
    references: dict[str, ReferenceConfig] = attrs.field(factory=dict)

    def __attrs_post_init__(self) -> None:
        _check_reference_parameters(self)


def _check_reference_parameters(config: ReferenceConfig | ConsumerConfig) -> None:
    protocol = config.parameters.get(PROTOCOL_KEY, config.protocol)
    if config.protocol is not None and protocol != config.protocol:
        raise ValueError("the protocol field and the 'protocol' parameter disagree")
    if protocol is not None and not comma_separated(protocol):
        raise ValueError("protocol needs at least one protocol name")
    check_url_keys(config, {key: value for key, value in config.parameters.items() if key != PROTOCOL_KEY})


@attrs.define(frozen=True, kw_only=True)
class ShutdownConfig:
    """How the application stops.

    It first tells callers it is stopping and leaves the registries, then
    keeps serving for ``unregister_wait``, so that callers notice and turn
    to other providers. It then stops taking calls and lets the running
    ones, served and made, finish before cancelling them. All of it takes
    at most ``grace``; what still runs then is cancelled. An application
    whose task is cancelled stops at once, without these waits.

    Attributes:
        unregister_wait: Seconds the services keep serving after they leave
            the registries; ``None`` waits 3, and nothing is waited for
            without registries.
        grace: Seconds stopping may take in all; ``None`` means 10. A server
            waits at most as long for its running calls.
    """

    unregister_wait: float | None = attrs.field(default=None, validator=non_negative)
    grace: float | None = attrs.field(
        default=None, validator=non_negative, metadata=url_parameter(SHUTWAIT_KEY, to_milliseconds)
    )


@attrs.define(frozen=True, kw_only=True)
class TLSConfig:
    """Secure with TLS the connections the application serves and those it opens.

    Servers and clients each build a TLS context from the files, unless code
    gives that side a context, which is used as it is. For ``tri`` it must
    offer ALPN ``h2``, as ``context.set_alpn_protocols(["h2"])`` does. Code
    may give the files as paths, which are kept as text.

    Attributes:
        cert_provider: Name of an apache_dubbo.cert_provider extension to
            obtain workload credentials for the application lifetime.
        ca_address: Certificate authority endpoint passed to that extension.
        ca_cert_path: Trust root used when contacting the authority.
        env_type: Environment identifier understood by the extension.
        oidc_token_path: Workload token file, read only by the extension.
        certfile: PEM file of the certificate chain to present, which a
            server requires and a client presents when asked.
        keyfile: PEM file of the private key of ``certfile``; ``None`` when
            ``certfile`` holds it.
        cafile: PEM file of the certificates to trust. A client trusts them
            instead of the system certificates; a server with them requires
            each client to present a certificate they sign.
        key_password: Password of the encrypted private key. Kept local.
        server_certfile: The server certificate chain, overriding the shared setting.
        server_keyfile: The server private key, overriding the shared setting.
        server_cafile: The server trust store, overriding the shared setting.
        server_key_password: The server private key password, overriding the shared setting.
        client_certfile: The client certificate chain, overriding the shared setting.
        client_keyfile: The client private key, overriding the shared setting.
        client_cafile: The client trust store, overriding the shared setting.
        client_key_password: The client private key password, overriding the shared setting.
        server_hostname: Name a client checks the server certificate carries;
            ``None`` takes the host of the provider.
        server_context: Context of the servers, in place of the files; only
            code can set it.
        client_context: Context of the clients, in place of the files; only
            code can set it.
    """

    cert_provider: str | None = attrs.field(default=None, validator=validators.optional(validators.min_len(1)))
    ca_address: str | None = attrs.field(default=None, repr=False)
    ca_cert_path: str | None = attrs.field(default=None, converter=converters.optional(os.fspath))
    env_type: str | None = None
    oidc_token_path: str | None = attrs.field(default=None, converter=converters.optional(os.fspath), repr=False)
    certfile: str | None = attrs.field(
        default=None, converter=converters.optional(os.fspath), metadata=url_parameter(TLS_CERT_FILE_KEY)
    )
    keyfile: str | None = attrs.field(
        default=None, converter=converters.optional(os.fspath), metadata=url_parameter(TLS_KEY_FILE_KEY)
    )
    cafile: str | None = attrs.field(
        default=None, converter=converters.optional(os.fspath), metadata=url_parameter(CA_CERT_FILE_KEY)
    )
    key_password: str | None = attrs.field(default=None, repr=False)
    server_certfile: str | None = attrs.field(default=None, converter=converters.optional(os.fspath))
    server_keyfile: str | None = attrs.field(default=None, converter=converters.optional(os.fspath))
    server_cafile: str | None = attrs.field(default=None, converter=converters.optional(os.fspath))
    server_key_password: str | None = attrs.field(default=None, repr=False)
    client_certfile: str | None = attrs.field(default=None, converter=converters.optional(os.fspath))
    client_keyfile: str | None = attrs.field(default=None, converter=converters.optional(os.fspath))
    client_cafile: str | None = attrs.field(default=None, converter=converters.optional(os.fspath))
    client_key_password: str | None = attrs.field(default=None, repr=False)
    server_hostname: str | None = attrs.field(default=None, metadata=url_parameter(TLS_SERVER_NAME_KEY))
    server_context: ssl.SSLContext | None = attrs.field(
        default=None, validator=validators.optional(validators.instance_of(ssl.SSLContext))
    )
    client_context: ssl.SSLContext | None = attrs.field(
        default=None, validator=validators.optional(validators.instance_of(ssl.SSLContext))
    )

    def __attrs_post_init__(self) -> None:
        if self.cert_provider is None and any(
            item is not None for item in (self.ca_address, self.ca_cert_path, self.env_type, self.oidc_token_path)
        ):
            raise ValueError("workload certificate settings require a cert_provider")


@attrs.define(frozen=True, kw_only=True)
class MetricsConfig:
    """Collect per-application counters and optional cumulative duration buckets.

    Read snapshots with ``app.metrics``, or serve ``app.prometheus()`` from
    an existing management endpoint. Disabled by default. To also expose
    recent RPC rates, set window_seconds. The window advances in bucket_count
    equal steps. enable_threadpool counts rejected handler and caller queues.
    Percentiles report the upper bound of the matching histogram bucket.
    A named apache_dubbo.metric_exporter receives one immutable snapshot
    every export_interval seconds. Each attempt has export_timeout seconds.
    """

    enabled: bool = False
    enable_rpc: bool = True
    enable_threadpool: bool = True
    window_seconds: float | None = attrs.field(default=None, validator=positive)
    bucket_count: int = attrs.field(default=10, validator=validators.gt(0))
    enable_registry: bool = True
    enable_metadata: bool = True
    rpc_level: str = attrs.field(default="method", validator=validators.in_(("method", "service", "application")))
    buckets_ms: tuple[int, ...] = attrs.field(default=(), converter=tuple)
    percentiles: tuple[float, ...] = attrs.field(default=(), converter=tuple)
    exporter: str | None = None
    export_interval: float = attrs.field(default=60.0, validator=validators.gt(0.0))
    export_timeout: float = attrs.field(default=1.0, validator=validators.gt(0.0))

    def __attrs_post_init__(self) -> None:
        if any(value <= 0 for value in self.buckets_ms) or tuple(sorted(set(self.buckets_ms))) != self.buckets_ms:
            raise ValueError("buckets_ms must be positive and strictly increasing")
        if self.percentiles and (
            not self.buckets_ms
            or any(not 0 < p <= 1 for p in self.percentiles)
            or len(set(self.percentiles)) != len(self.percentiles)
        ):
            raise ValueError("percentiles require buckets_ms and distinct fractions above zero and at most one")


@attrs.define(frozen=True, kw_only=True)
class TracingConfig:
    """Propagate W3C trace parents and allowlisted baggage, and record sampled spans.

    A parent supplies the sampling decision. The probability applies to
    roots. ``capacity`` bounds both local history and the optional exporter
    queue. The exporter is an apache_dubbo.span_exporter extension.
    export_timeout limits one delivery and the final queue drain in seconds.
    """

    enabled: bool = False
    sampling_probability: float = attrs.field(default=1.0, validator=[validators.ge(0), validators.le(1)])
    baggage_fields: tuple[str, ...] = attrs.field(default=(), converter=tuple)
    capacity: int = attrs.field(default=256, validator=validators.gt(0))
    exporter: str | None = None
    export_timeout: float = attrs.field(default=1.0, validator=validators.gt(0.0))


@attrs.define(frozen=True, kw_only=True)
class DubboConfig:
    """The complete configuration of one Dubbo application.

    Attributes:
        application: Identity of this application.
        registries: Registries keyed by the names that providers, services,
            consumers and references select them by.
        protocols: Protocols keyed by the names that providers and services
            select them by; ``tri`` with its defaults when none is defined.
        provider: Settings for services this application exposes.
        providers: Alternative sets of defaults, selected by a service's
            ``provider`` name. Define services only under ``provider.services``.
        consumer: Settings for services this application calls.
        config_center: Where to read further configuration and the rules
            that change calls; ``None`` uses a registry that serves as one,
            if any.
        metadata_reports: Separate reports keyed by registry name. An
            entry takes precedence over a shared report.
        metadata_report: Where application-level discovery stores metadata
            and the applications of each interface; ``None`` stores them in
            each registry.
        tls: TLS of the connections the application serves and opens;
            ``None`` leaves them in cleartext.
        shutdown: How the application stops.

    Raises:
        ValueError: A registry is defined but ``application.name`` is not;
            a provider, service, consumer or reference selects a registry or
            protocol that is not defined; or ``application.advertised_port``
            would be registered for several protocols, which cannot share
            one port.
    """

    application: ApplicationConfig = attrs.field(factory=ApplicationConfig)
    registries: dict[str, RegistryConfig] = attrs.field(factory=dict)
    protocols: dict[str, ProtocolConfig] = attrs.field(
        factory=lambda: {DEFAULT_PROTOCOL: ProtocolConfig(name=DEFAULT_PROTOCOL)}
    )
    provider: ProviderConfig = attrs.field(factory=ProviderConfig)
    providers: dict[str, ProviderConfig] = attrs.field(factory=dict)
    consumer: ConsumerConfig = attrs.field(factory=ConsumerConfig)
    config_center: ConfigCenterConfig | None = None
    metadata_report: MetadataReportConfig | None = None
    metadata_reports: dict[str, MetadataReportConfig] = attrs.field(factory=dict)
    tls: TLSConfig | None = None
    shutdown: ShutdownConfig = attrs.field(factory=ShutdownConfig)
    metrics: MetricsConfig = attrs.field(factory=MetricsConfig)
    tracing: TracingConfig = attrs.field(factory=TracingConfig)

    def __attrs_post_init__(self) -> None:
        if self.registries and self.application.name is None:
            raise ValueError("application.name is required once a registry is defined")
        if self.metadata_report is not None and self.metadata_report.registry is not None:
            _check_names("metadata_report", (self.metadata_report.registry,), self.registries, "registry")
            if self.metadata_report.registry in self.metadata_reports:
                raise ValueError(f"two metadata reports select registry {self.metadata_report.registry!r}")
        _check_names("metadata_reports", tuple(self.metadata_reports), self.registries, "registry")
        for name, report in self.metadata_reports.items():
            if report.registry not in (None, name):
                raise ValueError(f"metadata_reports entry {name!r} selects another registry {report.registry!r}")

        if self.application.advertised_port is not None:
            sharing = [name for name, protocol in self.protocols.items() if protocol.advertised_port is None]
            if len(sharing) > 1:
                raise ValueError(
                    f"application.advertised_port would be registered for the protocols {', '.join(map(repr, sharing))}; "
                    "set advertised_port on each of them"
                )

        # Field validators see one value; selected names refer to other sections.
        provider, consumer = self.provider, self.consumer
        _check_names("provider", provider.registries, self.registries, "registry")
        _check_names("provider", provider.protocols, self.protocols, "protocol")
        for name, profile in self.providers.items():
            if profile.services:
                raise ValueError(f"provider {name!r} supplies defaults only, define services in provider.services")
            _check_names(f"provider {name!r}", profile.registries, self.registries, "registry")
            _check_names(f"provider {name!r}", profile.protocols, self.protocols, "protocol")
        for name, service in provider.services.items():
            if service.provider is not None:
                _check_names(f"service {name!r}", (service.provider,), self.providers, "provider")
            _check_names(f"service {name!r}", service.registries, self.registries, "registry")
            _check_names(f"service {name!r}", service.protocols, self.protocols, "protocol")

        _check_names("consumer", consumer.registries, self.registries, "registry")
        for name, reference in consumer.references.items():
            _check_names(f"reference {name!r}", reference.registries, self.registries, "registry")

    def provider_for(self, name: str) -> ProviderConfig:
        """Return the provider defaults selected by the service named ``name``."""
        service = self.provider.services.get(name)
        if service is not None and service.provider is not None:
            return self.providers[service.provider]
        return self.provider


def _check_names(owner: str, selected: tuple[str, ...] | None, defined: Mapping[str, object], kind: str) -> None:
    for name in selected or ():
        if name not in defined:
            raise ValueError(f"{owner} selects undefined {kind} {name!r}")
