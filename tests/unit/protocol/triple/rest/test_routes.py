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
import typing
from typing import Annotated, Any

import dubbo
from dubbo.protocol.triple.rest.routes import served_routes
from dubbo.serialization.json import JsonSerialization
from dubbo.url import URL

_JSON = JsonSerialization(URL(protocol="tri"))


@dubbo.service("test.Items")
class _Items(typing.Protocol):
    @dubbo.get("/items/{id}")
    async def get(self, id: Annotated[int, dubbo.Path]) -> str: ...

    @dubbo.get("/items/{id}/events")
    def watch(self, id: int) -> dubbo.ServerStream[str]: ...

    def tail(self, id: int) -> dubbo.ServerStream[str]: ...

    @dubbo.route("/test.Items/any", methods=["*"])
    async def any(self) -> str: ...


def _routes(name: str, **options: Any) -> list[tuple[str, bool, bool]]:
    """The path of each route of the method ``name``, whether it is the default one, and whether it carries the method."""
    definition = dubbo.get_definition(_Items)
    routes = served_routes(definition, definition.method(name), _JSON, **options)
    return [(served.route.path, served.default, served.messages is not None) for served in routes]


def test_a_server_streaming_method_is_carried_on_the_routes_it_declares_alone() -> None:
    assert _routes("watch") == [("/items/{id}/events", False, True)]
    assert _routes("tail") == [("/test.Items/tail", True, False)]


def test_the_routes_of_a_method_stay_beside_a_default_mapping_that_cannot_carry_it() -> None:
    assert _routes("get", explicit=True) == [("/items/{id}", False, True), ("/test.Items/get", True, False)]
    assert _routes("watch", explicit=True) == [("/items/{id}/events", False, True), ("/test.Items/watch", True, False)]


def test_a_route_of_every_method_on_the_default_path_takes_the_place_of_the_default_mapping() -> None:
    assert _routes("any", explicit=True, path="test.Items") == [("/test.Items/any", False, True)]
