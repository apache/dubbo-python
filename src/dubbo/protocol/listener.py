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

"""Observe exported services and the invokers opened for their providers."""

import typing
from contextlib import AsyncExitStack

from dubbo.constants import INVOKER_LISTENER_KEY
from dubbo.extension import extension_point, extensions
from dubbo.rpc.invocation import Invocation, Invoker, Result
from dubbo.url import URL
from dubbo.utils.converters import comma_separated

__all__ = ["Listener", "listen", "listen_to_provider"]


@extension_point("apache_dubbo.listener")
class Listener(typing.Protocol):
    """Observe one service export or one provider of a reference.

    Register the implementation under ``apache_dubbo.listener``. Its
    constructor receives the bound URL. ``opened`` runs after export or
    referral. Each successful open is paired with ``closed`` in reverse
    order, including when a later listener fails to open. The hooks may
    run in different tasks.
    """

    def __init__(self, url: URL) -> None: ...

    async def opened(self) -> None:
        """Observe the new endpoint."""
        ...

    async def closed(self) -> None:
        """Release the listener's resources after the endpoint closes."""
        ...


async def listen(stack: AsyncExitStack, url: URL, key: str) -> None:
    """Open the listeners selected by the endpoint, pairing their finalizers on the stack."""
    for name in url.get_parameter(key, comma_separated, ()):
        listener = extensions.get(Listener, name)(url)
        await listener.opened()
        stack.push_async_callback(listener.closed)


async def listen_to_provider(invoker: Invoker) -> Invoker:
    """Wrap a provider invoker in the lifetime of its listeners."""
    if not invoker.url.parameters.get(INVOKER_LISTENER_KEY):
        return invoker
    async with AsyncExitStack() as stack:
        await listen(stack, invoker.url, INVOKER_LISTENER_KEY)
        stack.push_async_callback(invoker.aclose)
        return _Observed(invoker, stack.pop_all())


class _Observed(Invoker):
    def __init__(self, invoker: Invoker, stack: AsyncExitStack) -> None:
        self._invoker = invoker
        self._stack = stack

    @property
    def url(self) -> URL:
        return self._invoker.url

    @property
    def available(self) -> bool:
        return self._invoker.available

    async def invoke(self, invocation: Invocation) -> Result:
        return await self._invoker.invoke(invocation)

    async def aclose(self) -> None:
        await self._stack.aclose()
