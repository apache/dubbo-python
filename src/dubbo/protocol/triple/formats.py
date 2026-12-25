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

"""Resolve the media policy against a local contract before publishing it."""

from typing import Any

from dubbo.constants import (
    DEFAULT_JAVA_SERIALIZATION,
    REST_DEFAULT_MAPPING_KEY,
    REST_DISALLOWED_CONTENT_TYPES_KEY,
    REST_ENABLED_KEY,
    REST_KEY,
    SERIALIZATION_KEY,
    TRI_CONTENT_TYPE_KEY,
    TRI_CONTENT_TYPES_KEY,
    TRI_HTTP1_PORT_KEY,
    TRIPLE_KEY,
)
from dubbo.extension import extensions
from dubbo.protocol.media import (
    CUSTOM,
    HTTP_JSON,
    HTTP_PROTO,
    JSON,
    PROTO,
    WRAPPERS,
    advertise,
    http1_port,
    is_capability,
    is_http,
    media_type,
)
from dubbo.rpc.definition import Method, RpcType, Service, method_key
from dubbo.serialization import Codec, get_java_serialization
from dubbo.serialization.json import JsonSerialization
from dubbo.serialization.protobuf import ProtobufSerialization
from dubbo.url import URL
from dubbo.utils.annotations import unannotated
from dubbo.utils.converters import boolean, comma_separated

from .base import TripleCodec
from .messages import GrpcMessages, grpc_messages, takes_messages, wrapped_messages


def _types(value: str) -> set[str]:
    return {media_type(item) for item in value.split(",")}


def _compatible(name: str, method: Method, overloaded: bool) -> bool:
    unary = method.rpc_type is RpcType.UNARY
    if name in WRAPPERS:
        return unary and not takes_messages(method)
    if name == HTTP_PROTO or name.startswith(CUSTOM):
        return unary and takes_messages(method)
    if name in (HTTP_JSON, JSON):
        return not overloaded and (unary or (name == JSON and takes_messages(method)))
    return name == PROTO


def provider_formats(url: URL, service: Service) -> tuple[URL, dict[str, set[str]], frozenset[str]]:
    """Return publishable capability keys, the effective media set of each method, and the streams that take JSON.

    The last are the server-streaming methods whose content types name
    JSON. They take it on the HTTP routes they declare alone, so it is in
    neither their media set nor the capabilities.
    """
    defaults = url.get_parameter(TRI_CONTENT_TYPES_KEY, _types, None)
    options = url.get_method_parameters(TRI_CONTENT_TYPES_KEY, _types)
    if defaults is None and not options:
        return url, {}, frozenset()
    prefix = f"{TRIPLE_KEY}.{REST_KEY}."
    http = url.get_parameter(prefix + REST_ENABLED_KEY, boolean, True) and url.get_parameter(
        prefix + REST_DEFAULT_MAPPING_KEY, boolean, True
    )
    blocked = {
        value.lower() for value in url.get_parameter(prefix + REST_DISALLOWED_CONTENT_TYPES_KEY, comma_separated, ())
    }
    methods: dict[str, set[str]] = {}
    streams: set[str] = set()
    for method in service.methods:
        name = method.name
        allowed = options.get(name, defaults or {PROTO})
        if defaults is not None:
            allowed = allowed & defaults
        overloaded = not isinstance(method_key(service, name, method), str)
        available = {
            value
            for value in allowed
            if _compatible(value, method, overloaded) and (not is_http(value) or (http and value not in blocked))
        }
        if name in methods:
            available &= methods[name]
        if not available:
            raise ValueError(f"no compatible Triple content type for {service.interface}.{name}")
        methods[name] = available
        if method.rpc_type is RpcType.SERVER_STREAM and HTTP_JSON in allowed and http and HTTP_JSON not in blocked:
            streams.add(name)
    parameters = {k: v for k, v in url.parameters.items() if not is_capability(k)}
    parameters.update(advertise(methods))
    if TRI_HTTP1_PORT_KEY in url.parameters and TRI_CONTENT_TYPES_KEY + ".h1" in parameters:
        parameters[TRI_HTTP1_PORT_KEY] = str(http1_port(url.parameters[TRI_HTTP1_PORT_KEY]))
    return url.replace(parameters=parameters), methods, frozenset(streams)


def selecting_methods(url: URL, service: Service) -> frozenset[str]:
    """Return the names of the methods of ``service`` whose calls the reference ``url`` always gives a content type.

    They are all of them when the reference names one, else those it names
    one for. Their values travel as that content type says, never in the
    serialization of the reference.
    """
    if TRI_CONTENT_TYPE_KEY in url.parameters:
        return frozenset(method.name for method in service.methods)
    return frozenset(
        method.name for method in service.methods if f"{method.name}.{TRI_CONTENT_TYPE_KEY}" in url.parameters
    )


def with_default_serialization(url: URL, service: Service, *, server: bool) -> URL:
    """Use the local contract for an explicit media selection without a legacy serialization."""
    if SERIALIZATION_KEY in url.parameters:
        return url
    if not server:
        # Only the methods left to the serialization of the reference decide it.
        selecting = selecting_methods(url, service)
        if selecting and any(not takes_messages(method) for method in service.methods if method.name not in selecting):
            return url.update_parameters({SERIALIZATION_KEY: DEFAULT_JAVA_SERIALIZATION})
        return url
    key = TRI_CONTENT_TYPES_KEY
    if not any(k == key or k.endswith("." + key) for k in url.parameters):
        return url
    if any(not takes_messages(method) for method in service.methods):
        # A JSON-only service can use Python models without a Java class name.
        if _types(url.parameters[key]) <= {JSON, HTTP_JSON}:
            return url.update_parameters({SERIALIZATION_KEY: "json"})
        return url.update_parameters({SERIALIZATION_KEY: DEFAULT_JAVA_SERIALIZATION})
    return url


def messages_for(url: URL, method: Method, name: str, *, overloaded: bool = False) -> GrpcMessages:
    """Build the codecs selected by the local policy for this method and media type."""
    if not _compatible(name, method, overloaded):
        raise ValueError(f"{name} cannot carry {method.name}")
    if name in (HTTP_JSON, JSON):
        return grpc_messages(JsonSerialization(url), method)
    if name.startswith(CUSTOM):
        codec = extensions.get(TripleCodec, name.removeprefix(CUSTOM))()
        if codec.content_type != name:
            raise ValueError(f"mismatched Triple codec for {name}")

        def message_codec(annotation: Any) -> Codec[tuple[Any, ...]]:
            cls = unannotated(annotation)

            def encode(values: tuple[Any, ...]) -> bytes:
                if not isinstance(values[0], cls):
                    raise TypeError(f"expected {cls.__name__}")
                return codec.encode(values[0])

            def decode(data: bytes) -> tuple[Any, ...]:
                value = codec.decode(data, cls)
                if not isinstance(value, cls):
                    raise ValueError(f"expected {cls.__name__}")
                return (value,)

            return Codec(encode=encode, decode=decode)

        return GrpcMessages(
            content_subtype=name, request=message_codec(method.request[0].type), response=message_codec(method.response)
        )
    if takes_messages(method):
        return grpc_messages(ProtobufSerialization(url), method)
    # Binary Java requests use a Wrapper even under the historical +proto name.
    serialization = get_java_serialization(url.update_parameters({SERIALIZATION_KEY: DEFAULT_JAVA_SERIALIZATION}))
    return wrapped_messages(serialization, method, wire_name="hessian4")
