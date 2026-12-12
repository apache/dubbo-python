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

"""Local method policies applied once around a call, outside any retries."""

from collections import OrderedDict
from collections.abc import Mapping
from copy import deepcopy
from functools import partial
from typing import cast

from dubbo.exceptions import RemoteError, RpcError, Status
from dubbo.extension import extensions
from dubbo.rpc.definition import RpcType
from dubbo.rpc.invocation import Invocation, Invoke, Result
from dubbo.url import METHOD_POLICIES, URL

from .base import Filter

__all__ = ["PolicyFilter"]


class PolicyFilter:
    """Validate before fallback and caching. A fallback never enters the cache."""

    def __init__(self, url: URL, *, consumer: bool = False) -> None:
        policies = cast(Mapping[str, Mapping[str, str]], url.attributes[METHOD_POLICIES])
        defaults = policies.get("", {})
        self._chains = {}
        for method, overrides in policies.items():
            handlers = []
            # Build from the inside out, independent of configuration order.
            for policy in ("cache", "mock", "validation"):
                name = overrides.get(policy, defaults.get(policy))
                if not name or name == "false":
                    continue
                if policy == "mock":
                    mode, _, extension = name.partition(":")
                    if mode not in ("force", "fail") or not extension:
                        raise ValueError("mock must be force:name or fail:name")
                    handler = _Fallback(extensions.get(Filter, extension)(url), force=mode == "force")
                elif policy == "cache" and name == "lru" and consumer:
                    handler = _Cache()
                else:
                    handler = extensions.get(Filter, name)(url)
                handlers.append(handler)
            self._chains[method] = handlers

    async def invoke(self, call_next: Invoke, invocation: Invocation) -> Result:
        for handler in self._chains.get(invocation.method, self._chains.get("", ())):
            call_next = partial(handler.invoke, call_next)
        return await call_next(invocation)


class _Fallback:
    def __init__(self, handler: Filter, *, force: bool) -> None:
        self._handler = handler
        self._force = force

    async def invoke(self, call_next: Invoke, invocation: Invocation) -> Result:
        if invocation.definition.rpc_type is not RpcType.UNARY:
            return await call_next(invocation)
        if self._force:
            result = Result(error=RpcError(Status.UNAVAILABLE, "forced fallback"))
        else:
            result = await call_next(invocation)
            error = result.error
            if (
                not isinstance(error, RpcError)
                or isinstance(error, RemoteError)
                or error.status is not Status.UNAVAILABLE
            ):
                return result

        async def original(request: Invocation) -> Result:
            return result

        return await self._handler.invoke(original, invocation)


class _Cache:
    """Keep up to 128 successful, attachment-free replies per local reference policy."""

    def __init__(self) -> None:
        self._values: OrderedDict[tuple[object, ...], Result] = OrderedDict()

    async def invoke(self, call_next: Invoke, invocation: Invocation) -> Result:
        if (
            invocation.generic
            or invocation.definition.rpc_type is not RpcType.UNARY
            or any(type(arg) not in (str, bytes, int, bool, type(None)) for arg in invocation.arguments)
        ):
            return await call_next(invocation)
        # Include every attachment, including tenant and routing keys. Avoid
        # retaining any request with authentication material in the cache.
        fields = tuple(invocation.attachments.items())
        if any(name.lower() in ("authorization", "token", "cookie", "signature") for name, _ in fields):
            return await call_next(invocation)
        key = (
            invocation.method,
            invocation.content_type,
            tuple((type(arg), arg) for arg in invocation.arguments),
            fields,
        )
        cached = self._values.get(key)
        if cached is not None:
            self._values.move_to_end(key)
            return deepcopy(cached)
        result = await call_next(invocation)
        if result.error is None and not result.attachments:
            try:
                self._values[key] = deepcopy(result)
            except Exception:
                return result
            if len(self._values) > 128:
                self._values.popitem(last=False)
        return result
