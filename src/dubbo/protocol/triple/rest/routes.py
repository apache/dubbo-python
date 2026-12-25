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

"""The routes plain HTTP reaches the methods of a served service on."""

import attrs

from dubbo.rpc.definition import Method, RpcType, Service
from dubbo.rpc.rest import ANY_METHOD, HttpRoute
from dubbo.serialization.json import JsonSerialization

from ..routes import ServedMethod
from .transcoding import RouteMessages, route_messages

__all__ = ["RoutedMethod", "ServedRoute", "served_routes"]

_BUILT_IN = "it is built into the protocol"


@attrs.define(frozen=True, kw_only=True)
class ServedRoute:
    """A route plain HTTP reaches a served method on.

    Attributes:
        route: The route; for a method without one of its own,
            ``/{interface}/{method}`` with ``GET`` and ``POST``, which
            carries a unary method alone.
        default: Whether the route is that of a method without one of its own.
        messages: How the values of the method travel on the route; ``None`` when they cannot.
        unbound: Why the route cannot carry the method, when it cannot.
    """

    route: HttpRoute
    default: bool
    messages: RouteMessages | None
    unbound: str = ""


# A served method with the routes plain HTTP reaches it on.
RoutedMethod = tuple[ServedMethod, tuple[ServedRoute, ...]]


def served_routes(
    definition: Service,
    method: Method,
    json: JsonSerialization,
    *,
    path: str | None = None,
    explicit: bool = False,
    alias: bool = False,
) -> tuple[ServedRoute, ...]:
    """Return the routes plain HTTP reaches ``method`` on, each with how it carries the method or why it cannot.

    ``method`` is one of ``definition``, or one built into the protocol for
    its service, such as ``$invoke``.

    Raises:
        TypeError: The method declares a route that plain HTTP cannot carry it on.
    """
    routes: list[ServedRoute] = []
    if method.http_routes and not alias:
        for route in method.http_routes:
            try:
                routes.append(ServedRoute(route=route, default=False, messages=route_messages(method, route, json)))
            except TypeError as error:
                raise TypeError(
                    f"{definition.interface}.{method.name} cannot be served on {route.path}: {error}"
                ) from None
        if not explicit or any(
            r.route.path == f"/{path}/{method.name}" and r.route.methods & {"POST", ANY_METHOD} for r in routes
        ):
            return tuple(routes)

    # A method without a route of its own is on the default mapping, which answers 501 when it cannot carry it;
    # the method is still served over gRPC.
    route = HttpRoute(
        path=f"/{path or definition.interface}/{method.name}", methods=("POST",) if explicit else ("GET", "POST")
    )
    if method not in definition.methods:
        # A built-in method, such as $invoke, is not carried over plain HTTP.
        return (ServedRoute(route=route, default=True, messages=None, unbound=_BUILT_IN),)
    if method.rpc_type is not RpcType.UNARY:
        unbound = "a streaming method is called over gRPC, or a server-streaming one on a route it declares"
        return (*routes, ServedRoute(route=route, default=True, messages=None, unbound=unbound))
    try:
        return (*routes, ServedRoute(route=route, default=True, messages=route_messages(method, route, json)))
    except TypeError as error:
        return (*routes, ServedRoute(route=route, default=True, messages=None, unbound=str(error)))
