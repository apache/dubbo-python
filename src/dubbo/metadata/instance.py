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

"""The metadata an application instance registers, which locates the metadata of its services, and those services' URLs."""

from collections.abc import Mapping
from typing import Self

import attrs

from dubbo.constants import (
    ENDPOINTS_KEY,
    GROUP_KEY,
    INTERFACE_KEY,
    METADATA_REVISION_KEY,
    METADATA_SERVICE_URL_PARAMS_KEY,
    METADATA_SERVICE_VERSION_KEY,
    METADATA_STORAGE_TYPE_KEY,
    SERIALIZATION_KEY,
    TIMESTAMP_KEY,
    VERSION_KEY,
    MetadataType,
)
from dubbo.exceptions import DubboError
from dubbo.url import URL
from dubbo.utils.cache import Snapshot
from dubbo.utils.json import dump_json, load_json

from .info import EMPTY_REVISION, MetadataInfo
from .report import MetadataReport

__all__ = [
    "METADATA_SERVICE_V1",
    "METADATA_SERVICE_V1_SERIALIZATION",
    "METADATA_SERVICE_V1_VERSION",
    "METADATA_SERVICE_V2",
    "METADATA_SERVICE_V2_VERSION",
    "InstanceMetadata",
    "MetadataType",
    "instance_metadata",
    "read_metadata",
]

# The interface and the version of each MetadataService an instance may serve; its group is the application name.
METADATA_SERVICE_V1 = "org.apache.dubbo.metadata.MetadataService"
METADATA_SERVICE_V1_VERSION = "1.0.0"
METADATA_SERVICE_V2 = "org.apache.dubbo.metadata.MetadataServiceV2"
METADATA_SERVICE_V2_VERSION = "2.0.0"
# The format the MetadataService 1.0.0 carries its values in, over any protocol.
METADATA_SERVICE_V1_SERIALIZATION = "hessian2"


def instance_metadata(
    info: MetadataInfo,
    storage: MetadataType,
    urls: list[URL],
    metadata_service: Mapping[str, str] | None,
    metadata_version: str | None,
) -> dict[str, str]:
    """Return the metadata an instance serving ``urls`` registers for ``info``, stored as ``storage`` says.

    ``metadata_service`` holds the URL parameters of the MetadataService the
    instance publishes, among them its ``version``, ``protocol`` and
    ``port``, and ``metadata_version`` the latest version it serves, which a
    consumer that knows it calls instead; both are ``None`` when the
    instance serves none.
    """
    ports = {url.protocol: url.port for url in urls}
    values = {
        METADATA_REVISION_KEY: info.revision,
        METADATA_STORAGE_TYPE_KEY: str(storage),
        ENDPOINTS_KEY: dump_json([{"port": port, "protocol": protocol} for protocol, port in ports.items()]),
    }
    if metadata_service is not None:
        values[METADATA_SERVICE_URL_PARAMS_KEY] = dump_json(dict(metadata_service))
        values[METADATA_SERVICE_VERSION_KEY] = metadata_version or metadata_service[VERSION_KEY]

    return values


@attrs.define(frozen=True, kw_only=True)
class InstanceMetadata:
    """What the metadata of a registered instance tells about its services.

    Attributes:
        host: Host of the instance.
        port: Port of the instance.
        revision: Revision of the metadata of its services.
        storage: Where the metadata of its services is read.
        endpoints: The port of each protocol it serves.
        metadata_service: Where its MetadataService is called, with the
            interface and the version of the MetadataService, if it serves
            one: MetadataServiceV2 over tri when it says it serves 2.0.0,
            else the MetadataService 1.0.0 in hessian2 over the protocol it
            names.
        timestamp: When it registered, in milliseconds since the epoch,
            which the URLs of its services take unless they name their own.
    """

    host: str
    port: int
    revision: str
    storage: MetadataType
    endpoints: Mapping[str, int]
    metadata_service: URL | None
    timestamp: str | None = None

    @classmethod
    def from_metadata(cls, host: str, port: int, metadata: Mapping[str, str]) -> Self | None:
        """Read the ``metadata`` of the instance at ``host`` and ``port``, or return ``None`` if it serves nothing.

        Raises:
            ValueError: The metadata cannot be read.
        """
        revision = metadata.get(METADATA_REVISION_KEY)
        if not revision or revision == EMPTY_REVISION:
            return None

        try:
            storage = MetadataType(metadata.get(METADATA_STORAGE_TYPE_KEY) or MetadataType.LOCAL)
            endpoints = _endpoints(metadata.get(ENDPOINTS_KEY))
            service = _metadata_service(host, port, metadata) if storage is MetadataType.LOCAL else None
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"the metadata of the instance {host}:{port} cannot be read: {error}") from None

        return cls(
            host=host,
            port=port,
            revision=revision,
            storage=storage,
            endpoints=endpoints,
            metadata_service=service,
            timestamp=metadata.get(TIMESTAMP_KEY),
        )

    def service_urls(self, info: MetadataInfo) -> list[URL]:
        """Return the URL of each service ``info`` lists, at this instance.

        A URL is called on the path of its service, and names its interface
        in the parameter ``interface`` when the two differ. A parameter the
        service does not name comes from the instance, as its ``timestamp``.
        """
        instance = {TIMESTAMP_KEY: self.timestamp} if self.timestamp else {}
        urls = []
        for service in info.services.values():
            port = service.port if service.port > 0 else self.endpoints.get(service.protocol, self.port)
            identity = {GROUP_KEY: service.group, VERSION_KEY: service.version}
            if service.name != service.path:
                identity[INTERFACE_KEY] = service.name
            urls.append(
                URL(
                    protocol=service.protocol,
                    host=self.host,
                    port=port,
                    path=service.path,
                    parameters={
                        **instance,
                        **service.params,
                        **{key: value for key, value in identity.items() if value},
                    },
                )
            )

        return urls


async def read_metadata(
    app: str, instance: InstanceMetadata, report: MetadataReport, consumer: URL
) -> MetadataInfo | None:
    """Return the metadata of ``app`` at the revision of ``instance``, from where ``instance`` says it is stored.

    Remote metadata is read from ``report``, and local metadata from the
    MetadataService of ``instance``, called with the parameters and the
    attributes of ``consumer``, such as those of TLS. ``None`` means the
    metadata is not stored there.

    Raises:
        ValueError: The metadata cannot be read, or the instance serves no MetadataService.
        DubboError: The report or the call failed.
        OSError: The report or the instance cannot be reached.
    """
    if instance.storage is MetadataType.REMOTE:
        center = getattr(report, "url", None)
        snapshot = Snapshot.for_center(center, "metadata", app, instance.revision) if center else None
        if snapshot is None:
            return await report.get_app_metadata(app, instance.revision)
        try:
            info = await report.get_app_metadata(app, instance.revision)
        except (DubboError, OSError):
            entry = await snapshot.read()
            if entry is None:
                raise
            cached = MetadataInfo.from_json(entry[0])
            if cached.app != app:
                raise ValueError("cached metadata belongs to another application") from None
            return cached
        if info is None or info.app != app:
            await snapshot.write(None)
        else:
            # Registered tokens and credentials must never be persisted in a discovery cache.
            urls = instance.service_urls(info)
            safe = all(str(url) == url.render_as_string(hide_secrets=False) for url in urls)
            await snapshot.write(info.to_json() if safe else None)
        return info
    if instance.metadata_service is None:
        raise ValueError("the instance serves no MetadataService")

    from .service.client import call_metadata_service

    service = instance.metadata_service
    url = consumer.replace(
        protocol=service.protocol,
        host=service.host,
        port=service.port,
        path=service.path,
        parameters={**consumer.parameters, **service.parameters, GROUP_KEY: app},
    )
    return await call_metadata_service(url, instance.revision)


def _endpoints(text: str | None) -> dict[str, int]:
    """Read the port of each protocol in ``text``, as in ``[{"port": 50051, "protocol": "tri"}]``."""
    items = load_json(text or "[]")
    if not isinstance(items, list):
        raise TypeError(f"endpoints must be a JSON array, not {text!r}")

    return {str(item["protocol"]): int(item["port"]) for item in items}


def _metadata_service(host: str, port: int, metadata: Mapping[str, str]) -> URL | None:
    """Return where the instance at ``host`` and ``port`` serves the MetadataService that ``metadata`` locates, if any."""
    text = metadata.get(METADATA_SERVICE_URL_PARAMS_KEY)
    if not text:
        return None

    params = load_json(text)
    if not isinstance(params, dict):
        raise TypeError(f"the MetadataService URL parameters must be a JSON object, not {text!r}")
    protocol = str(params["protocol"])
    # An instance on Triple that announces MetadataService v2 serves it; any other serves v1.
    if protocol == "tri" and metadata.get(METADATA_SERVICE_VERSION_KEY) == METADATA_SERVICE_V2_VERSION:
        path, parameters = METADATA_SERVICE_V2, {VERSION_KEY: METADATA_SERVICE_V2_VERSION}
    else:
        path, parameters = (
            METADATA_SERVICE_V1,
            {VERSION_KEY: METADATA_SERVICE_V1_VERSION, SERIALIZATION_KEY: METADATA_SERVICE_V1_SERIALIZATION},
        )

    return URL(protocol=protocol, host=host, port=int(params.get("port", port)), path=path, parameters=parameters)
