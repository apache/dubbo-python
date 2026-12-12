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

"""Select compatible Triple providers from the current directory before load balancing."""

from collections.abc import Sequence
from typing import Self

from dubbo.constants import SERIALIZATION_KEY, TRI_CONTENT_TYPE_KEY, TRI_HTTP_VERSION_KEY
from dubbo.exceptions import Status
from dubbo.protocol.media import JSON, PROTO, IncompatibleMedia, is_capability, is_http, media_type, supports
from dubbo.rpc.invocation import Invocation, Invoker
from dubbo.url import URL

from ..base import BaseCluster
from .base import Router, published


class MediaRouter(Router):
    """Use provider capabilities, never options merged into a consumer URL."""

    def __init__(self, url: URL, *, direct: bool = False, nested: bool = False) -> None:
        self._default = url.get_parameter(TRI_CONTENT_TYPE_KEY, media_type, None)
        self._methods = url.get_method_parameters(TRI_CONTENT_TYPE_KEY, media_type)
        self._h1 = url.parameters.get(TRI_HTTP_VERSION_KEY) == "1.1"
        self._direct = direct
        self._nested = nested
        self._filtered: dict[tuple[str, str | None, int], tuple[Sequence[Invoker], Sequence[Invoker]]] = {}
        self._declared: set[int] = set()

    def notify(self, invokers: Sequence[Invoker]) -> None:
        self._filtered.clear()
        self._declared = {id(i) for i in invokers if any(is_capability(key) for key in published(i).parameters)}

    def route(self, invokers: Sequence[Invoker], invocation: Invocation) -> Sequence[Invoker]:
        name = invocation.method
        request = invocation.content_type or self._methods.get(name, self._default)
        if self._h1 and (request is None or not is_http(request)):
            raise IncompatibleMedia(Status.INVALID_ARGUMENT, "HTTP/1.1 requires a unary HTTP content type")
        if not invokers or (request is None and not self._declared):
            return invokers
        key = (name, request, id(invokers))
        cached = self._filtered.get(key)
        if cached is not None and cached[0] is invokers:
            return cached[1]
        kept = []
        incompatible = False
        for candidate in invokers:
            # A child directory can change while the set of registries stays the same.
            if self._nested and isinstance(candidate, BaseCluster):
                try:
                    if candidate.directory.candidates(invocation):
                        kept.append(candidate)
                except IncompatibleMedia:
                    incompatible = True
                continue
            url = candidate.url
            if url.protocol != "tri" or (id(candidate) not in self._declared and request is None):
                if request is None:
                    kept.append(candidate)
                else:
                    incompatible = True
                continue
            expected = request or (JSON if url.parameters.get(SERIALIZATION_KEY) == "json" else PROTO)
            if supports(published(candidate).parameters, name, expected, self._h1, direct=self._direct):
                kept.append(candidate)
            else:
                incompatible = True
        if not kept and incompatible:
            raise IncompatibleMedia(
                Status.FAILED_PRECONDITION, f"no compatible Triple content type for {invocation.interface}.{name}"
            )
        result = invokers if len(kept) == len(invokers) else tuple(kept)
        if len(self._filtered) >= 128:
            self._filtered.clear()
        if not self._nested:
            self._filtered[key] = (invokers, result)
        return result

    async def __aenter__(self) -> Self:
        return self

    async def aclose(self) -> None:
        self._filtered.clear()
