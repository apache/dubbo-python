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

"""The methods of the services a Triple server serves, each found by the path, group and version of a request."""

import logging
from collections.abc import Mapping
from typing import Any

import attrs
from multidict import MultiDict

from dubbo.protocol.generic import builtin_methods
from dubbo.protocol.media import HTTP_JSON, PROTO, WRAPPERS
from dubbo.protocol.served import ServedService
from dubbo.rpc.context import serving
from dubbo.rpc.definition import Method, Service, method_key
from dubbo.rpc.invocation import Invocation, Invoke, Result
from dubbo.serialization import JavaSerialization, Serialization
from dubbo.url import URL

from .formats import messages_for
from .messages import GrpcMessages, WrappedCodec, grpc_messages, service_messages

__all__ = ["MethodKey", "RequestKey", "ServedMethod", "by_request", "invoke", "served_methods"]

_logger = logging.getLogger(__name__)

# The content types whose values travel in the serialization of the service.
_OF_THE_SERIALIZATION = frozenset((PROTO, *WRAPPERS))

# A method is served under its path and the group and version of its service.
MethodKey = tuple[bytes, bytes, bytes]
# A request finds a method by its path and the group and version it names, both ``None`` when it names neither.
RequestKey = tuple[bytes, bytes | None, bytes | None]


@attrs.define(frozen=True, kw_only=True)
class ServedMethod:
    """How to serve one method of an exported service, made once when the service is exported.

    Attributes:
        service: The exported service.
        method: The method.
        messages: How the values of the method travel. Making them checks
            that the format can carry the method, so a method it cannot
            carry fails the export instead of every call.
        subtype: Content-subtype of the messages, compared with each request's.
        invoke: Serves the calls of the method.
        formats: Enabled media and their local codecs. None keeps legacy dispatch.
        json: Whether the HTTP routes the method declares take JSON.
        media: The format selected for a single request.
        legacy: The original Wrapper codec for peers spelling Hessian as hessian2.
    """

    service: ServedService
    method: Method
    messages: GrpcMessages
    subtype: bytes
    invoke: Invoke
    formats: Mapping[str, GrpcMessages] | None = None
    json: bool = True
    media: str | None = None
    legacy: GrpcMessages | None = None
    overloads: Mapping[tuple[str, ...], "ServedMethod"] | None = None


def served_methods(
    service: ServedService,
    definition: Service,
    serialization: Serialization,
    *,
    formats: Mapping[str, set[str]] | None = None,
    json_streams: frozenset[str] = frozenset(),
    url: URL | None = None,
) -> dict[MethodKey, ServedMethod]:
    """Return how to serve the methods of ``definition``, by ``service`` in ``serialization``.

    In a format of Java objects, the service also serves the
    `dubbo.protocol.generic.builtin_methods`.

    A method whose content types in ``formats`` all carry their own
    codecs, such as JSON, is served in those alone, whatever
    ``serialization`` can carry. ``json_streams`` names the streaming
    methods whose HTTP routes take JSON beside ``formats``.

    Raises:
        TypeError: ``serialization`` cannot carry a method.
    """
    group, version = service.group.encode(), service.version.encode()

    invoke = service.invoker.invoke
    # 1. The methods whose content types all carry their own codecs travel in those, never in the serialization.
    own = {name for name, media in (formats or {}).items() if not media & _OF_THE_SERIALIZATION}
    codecs = service_messages(serialization, definition, without=own)
    methods: list[tuple[Method, Invoke, GrpcMessages | None]] = [
        (method, invoke, codecs.get(method_key(definition, method.name, method))) for method in definition.methods
    ]
    if isinstance(serialization, JavaSerialization):
        # Generic requests are legacy +proto Wrappers. Restrict their targets too,
        # including calls sent directly to $invoke without consulting discovery.
        generic = definition
        if formats:
            generic = attrs.evolve(definition, methods=tuple(m for m in definition.methods if PROTO in formats[m.name]))
        if not formats or generic.methods:
            declared = {method.name for method in definition.methods}
            methods.extend(
                (method, serve, grpc_messages(serialization, method))
                for method, serve in builtin_methods(generic, invoke, serialization)
                if method.name not in declared
            )

    served: dict[MethodKey, ServedMethod] = {}
    overloads: dict[str, dict[tuple[str, ...], ServedMethod]] = {}
    # 2. Each method is served under its paths.
    for method, serve, default in methods:
        path = f"/{service.path}/{method.name}".encode()
        selected = None
        if formats and method.name in formats:
            assert url is not None
            selected = {name: messages_for(url, method, name) for name in formats[method.name]}
        messages = default
        if messages is None:
            # No request finds the method without one of its content types, which then gives the codecs.
            assert selected is not None
            messages = selected[min(selected)]
        route = ServedMethod(
            formats=selected,
            json=selected is None or HTTP_JSON in selected or method.name in json_streams,
            legacy=messages if selected and isinstance(messages.request, WrappedCodec) else None,
            service=service,
            method=method,
            messages=messages,
            subtype=messages.content_subtype.encode("ascii"),
            invoke=serve,
        )
        if not isinstance(method_key(definition, method.name, method), str):
            assert isinstance(messages.request, WrappedCodec)
            candidates = overloads.setdefault(method.name, {})
            candidates[messages.request.signature] = route
            route = attrs.evolve(route, overloads=candidates)
        served[path, group, version] = route
        if definition.java_interface and service.path in (definition.interface, definition.java_interface):
            other = definition.java_interface if service.path == definition.interface else definition.interface
            alias = f"/{other}/{method.name}".encode()
            served[alias, group, version] = route

    return served


def by_request(methods: Mapping[MethodKey, ServedMethod]) -> dict[RequestKey, ServedMethod]:
    """Return ``methods`` as requests find them: each by its path, group and version, and by its path alone where one service has the path.

    A request that names no group or version so reaches the only service
    on its path, whatever the group and version of that service.
    """
    found: dict[RequestKey, ServedMethod] = dict(methods)
    paths: dict[bytes, list[ServedMethod]] = {}
    for (path, _, _), method in methods.items():
        paths.setdefault(path, []).append(method)
    for path, served in paths.items():
        if len(served) == 1:
            found[path, None, None] = served[0]
    return found


async def invoke(
    served: ServedMethod, arguments: tuple[Any, ...], attachments: MultiDict[str | bytes], peer: str | None
) -> Result:
    """Serve one call of ``served`` with ``arguments``; what its invoker raises instead of returning a result is logged and raised."""
    method = served.method
    invocation = Invocation(
        interface=served.service.interface,
        method=method.name,
        arguments=arguments,
        attachments=attachments,
        definition=method,
    )
    # The handler reads the attachments and the peer from the serving context.
    with serving(attachments, peer=peer):
        try:
            return await served.invoke(invocation)
        except Exception:
            _logger.exception(
                "Serving %s.%s raised instead of returning a result; its caller receives an internal error",
                invocation.interface,
                invocation.method,
            )
            raise
