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
from dubbo.protocol.served import ServedService
from dubbo.rpc.context import serving
from dubbo.rpc.definition import Method, Service
from dubbo.rpc.invocation import Invocation, Invoke, Result
from dubbo.serialization import JavaSerialization, Serialization

from .messages import GrpcMessages, grpc_messages

__all__ = ["MethodKey", "RequestKey", "ServedMethod", "by_request", "invoke", "served_methods"]

_logger = logging.getLogger(__name__)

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
    """

    service: ServedService
    method: Method
    messages: GrpcMessages
    subtype: bytes
    invoke: Invoke


def served_methods(
    service: ServedService, definition: Service, serialization: Serialization
) -> dict[MethodKey, ServedMethod]:
    """Return how to serve the methods of ``definition``, by ``service`` in ``serialization``.

    In a format of Java objects, the service also serves the
    `dubbo.protocol.generic.builtin_methods`.

    Raises:
        TypeError: ``serialization`` cannot carry a method.
    """
    group, version = service.group.encode(), service.version.encode()

    invoke = service.invoker.invoke
    methods: list[tuple[Method, Invoke]] = [(method, invoke) for method in definition.methods]
    if isinstance(serialization, JavaSerialization):
        methods += builtin_methods(definition, invoke, serialization)

    served: dict[MethodKey, ServedMethod] = {}
    for method, serve in methods:
        path = f"/{definition.interface}/{method.name}".encode()
        messages = grpc_messages(serialization, method)
        served[path, group, version] = ServedMethod(
            service=service,
            method=method,
            messages=messages,
            subtype=messages.content_subtype.encode("ascii"),
            invoke=serve,
        )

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
