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

from .base import Router, published

# Sequences of providers a router remembers the narrowing of.
_MAX_FILTERED = 128


class MediaRouter(Router):
    """Keeps the providers that publish the content type of the call, read from what each published.

    It routes the providers of one registry, or those a reference names by
    URL. ``direct`` takes a provider that publishes no capability as
    serving any content type, as one the reference names by URL. In a
    mixed directory, the invokers in ``registries`` route their own providers
    after the outer cluster selects one of them.

    Raises:
        IncompatibleMedia: From ``route``, when no provider serves the
            content type of the call.
    """

    def __init__(self, url: URL, *, direct: bool = False, registries: Sequence[Invoker] = ()) -> None:
        self._default = url.get_parameter(TRI_CONTENT_TYPE_KEY, media_type, None)
        self._methods = url.get_method_parameters(TRI_CONTENT_TYPE_KEY, media_type)
        self._h1 = url.parameters.get(TRI_HTTP_VERSION_KEY) == "1.1"
        self._direct = direct
        self._registries = {id(i) for i in registries}
        # What each sequence of providers narrows to for a method and content type, None when none serves it.
        self._filtered: dict[tuple[str, str | None, int], tuple[Sequence[Invoker], Sequence[Invoker] | None]] = {}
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

        # 1. The same providers, method and content type narrow as before.
        key = (name, request, id(invokers))
        cached = self._filtered.get(key)
        if cached is None or cached[0] is not invokers:
            # 2. Otherwise each provider is asked once, and the answer kept.
            if len(self._filtered) >= _MAX_FILTERED:
                self._filtered.clear()
            cached = self._filtered[key] = (invokers, self._compatible(invokers, name, request))
        # Registry availability can change without a new list of direct providers.
        if cached[1] is None or (
            self._registries and all(id(i) in self._registries and not i.available for i in cached[1])
        ):
            raise IncompatibleMedia(
                Status.FAILED_PRECONDITION, f"no compatible Triple content type for {invocation.interface}.{name}"
            )
        return cached[1]

    async def __aenter__(self) -> Self:
        return self

    async def aclose(self) -> None:
        self._filtered.clear()

    def _compatible(self, invokers: Sequence[Invoker], method: str, request: str | None) -> Sequence[Invoker] | None:
        """Return those of ``invokers`` that serve ``request``, ``invokers`` itself when all do and None when none does."""
        kept = []
        for candidate in invokers:
            if id(candidate) in self._registries:
                kept.append(candidate)
                continue
            url = candidate.url
            if url.protocol != "tri" or (id(candidate) not in self._declared and request is None):
                if request is None:
                    kept.append(candidate)
            else:
                expected = request or (JSON if url.parameters.get(SERIALIZATION_KEY) == "json" else PROTO)
                if supports(published(candidate).parameters, method, expected, self._h1, direct=self._direct):
                    kept.append(candidate)
        if not kept:
            return None
        return invokers if len(kept) == len(invokers) else tuple(kept)
