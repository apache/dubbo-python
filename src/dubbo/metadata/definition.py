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

"""Provider definitions consumed by Dubbo metadata tools, separate from discovery revisions."""

import re
from typing import Any
from urllib.parse import quote_plus

import attrs

from dubbo.constants import (
    APPLICATION_KEY,
    GROUP_KEY,
    INTERFACE_KEY,
    METHODS_KEY,
    SERIALIZATION_KEY,
    SIDE_KEY,
    VERSION_KEY,
)
from dubbo.protocol.java import java_type_name
from dubbo.rpc.definition import Service
from dubbo.serialization import get_java_serialization
from dubbo.url import URL
from dubbo.utils.json import dump_json

__all__ = ["ServiceDefinition"]

# Definitions are long lived. Never include unknown parameters, credentials or the provider's token.
_KEYS = (APPLICATION_KEY, INTERFACE_KEY, VERSION_KEY, GROUP_KEY, SIDE_KEY, METHODS_KEY, SERIALIZATION_KEY)


@attrs.frozen(kw_only=True)
class ServiceDefinition:
    """One provider's method signatures, indexed by interface, version, group and application."""

    interface: str
    version: str
    group: str
    application: str
    content: str

    @property
    def path(self) -> str:
        """ZooKeeper's path below the report root. Empty version and group are omitted."""
        parts = ("metadata", quote_plus(self.interface), self.version, self.group, "provider", self.application)
        return "/".join(part for part in parts if part)

    @property
    def identifier(self) -> str:
        """Nacos data ID, including the positions of empty fields."""
        return ":".join((self.interface, self.version, self.group, "provider", self.application))

    @classmethod
    def from_service(cls, service: Service, url: URL) -> "ServiceDefinition":
        """Describe the callable methods of a registered URL, including its overloads.

        Raises:
            ValueError: A key component is not a single path segment.
            TypeError: A declared value has no Java type.
        """
        parameters = {key: url.parameters[key] for key in _KEYS if key in url.parameters}
        interface = parameters.setdefault(INTERFACE_KEY, url.path or service.interface)
        application = parameters[APPLICATION_KEY]
        group = parameters.get(GROUP_KEY, "")
        version = parameters.get(VERSION_KEY, "")
        if any("/" in part or part in (".", "..") for part in (application, version, group)):
            raise ValueError("a service definition requires single path segments for application, version and group")
        protobuf = url.protocol == "tri" and parameters.get(SERIALIZATION_KEY, "protobuf") == "protobuf"
        java = None if protobuf else get_java_serialization(url)

        def type_name(annotation: Any) -> str:
            if java is not None:
                return java_type_name(java, annotation)
            return _protobuf_name(annotation)

        methods = [
            {
                "name": method.name,
                "parameterTypes": [type_name(p.type) for p in method.request],
                "returnType": type_name(method.response),
            }
            for method in service.methods
        ]
        content = dump_json({"canonicalName": interface, "methods": methods, "parameters": parameters})
        return cls(interface=interface, application=application, version=version, group=group, content=content)


def _protobuf_name(annotation: Any) -> str:
    """Resolve a protobuf message to its generated Java binary name."""
    descriptor = annotation.DESCRIPTOR
    file = descriptor.file
    options = file.GetOptions()
    package = options.java_package or file.package
    name = descriptor.full_name.removeprefix(file.package + ".").replace(".", "$")
    if not options.java_multiple_files:
        outer = options.java_outer_classname
        if not outer:
            stem = file.name.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            outer = "".join(word[:1].upper() + word[1:] for word in re.findall("[a-zA-Z]+|[0-9]+", stem))
            if (
                outer in file.message_types_by_name
                or outer in file.enum_types_by_name
                or outer in file.services_by_name
            ):
                outer += "OuterClass"
        name = f"{outer}${name}"
    return f"{package}.{name}" if package else name
