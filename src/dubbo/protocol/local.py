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

"""Calls a reference makes in process to a service of its own application."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

import anyio
import attrs
from multidict import MultiDict

from dubbo.constants import (
    DEFAULT_JAVA_SERIALIZATION,
    DEFAULT_SHUTWAIT,
    GENERIC_KEY,
    RETURN_KEY,
    SERIALIZATION_KEY,
    SHUTWAIT_KEY,
    TIMEOUT_KEY,
    TOKEN_KEY,
)
from dubbo.exceptions import RpcError, Status
from dubbo.extension import Resource
from dubbo.rpc.context import serving
from dubbo.rpc.definition import RpcType, Service
from dubbo.rpc.invocation import Invocation, Invoke, Invoker, Result, method_timeout
from dubbo.serialization import Codec, JavaSerialization, get_java_serialization
from dubbo.url import URL
from dubbo.utils.async_ import release_shield
from dubbo.utils.converters import boolean, milliseconds

from .generic import GenericInvoker, invoke_arguments
from .served import call_within

__all__ = ["LocalInvoker", "LocalService"]


class LocalService(Resource):
    """A service the references of its application call in process, from its creation until it closes.

    It is found under the service key of ``invoker.url`` in the table of
    the application scope of that URL, which a `LocalInvoker` reads at each
    call. It owns ``invoker``, which serves the calls through the filters of
    the service.

    Attributes:
        url: The URL the service serves its local calls with.
        definition: The contract of the service.
        invoker: What serves its calls.

    Raises:
        ValueError: The application already serves a service of that key
            locally.
    """

    def __init__(self, invoker: Invoker, definition: Service) -> None:
        self.url = invoker.url
        self.definition = definition
        self.invoker = invoker
        self._grace = self.url.get_parameter(SHUTWAIT_KEY, milliseconds, DEFAULT_SHUTWAIT)
        self._running: set[anyio.CancelScope] = set()
        self._idle: anyio.Event | None = None
        services = _services(self.url)
        if self.url.service_key in services:
            raise ValueError(f"duplicate local service {self.url.service_key!r}")
        services[self.url.service_key] = self

    @contextmanager
    def running(self) -> Generator[anyio.CancelScope]:
        """Run the block as a call of the service, in a scope that closing the service cancels once its grace is over."""
        with anyio.CancelScope() as scope:
            self._running.add(scope)
            try:
                yield scope
            finally:
                self._running.discard(scope)
                if not self._running and self._idle is not None:
                    self._idle.set()

    async def aclose(self) -> None:
        """Leave the table, wait up to the ``shutwait`` of the URL for the running calls, then cancel the rest.

        The cancelled calls end with ``UNAVAILABLE`` in the tasks of their
        callers, which run on. A cancelled close cancels the calls at once.
        """
        services = _services(self.url)
        if services.get(self.url.service_key) is not self:
            return

        del services[self.url.service_key]
        try:
            if self._running:
                self._idle = idle = anyio.Event()
                try:
                    # 1. The running calls get the grace to end, and those cancelled after it as long again.
                    with anyio.move_on_after(self._grace):
                        await idle.wait()
                    self._cancel()
                    with anyio.move_on_after(self._grace):
                        await idle.wait()
                except BaseException:
                    # 2. A cancelled close cancels them at once, and waits a moment for them to end.
                    self._cancel()
                    with release_shield():
                        await idle.wait()
                    raise
        finally:
            await self.invoker.aclose()

    def _cancel(self) -> None:
        for scope in self._running:
            scope.cancel()


def _services(url: URL) -> dict[str, LocalService]:
    """Return the services the application of ``url`` serves locally, by service key."""
    return url.scope.state.setdefault(LocalService, {})


@attrs.define(frozen=True, kw_only=True)
class _Bound:
    """What an invoker derives once from the service it calls."""

    service: LocalService
    token: str | None
    # The URL of the service under the timeouts of the reference, and the timeout of each method it gives.
    url: URL
    timeouts: dict[str, float]


class LocalInvoker(Invoker):
    """Calls the service of the service key of ``url`` that its application serves locally, in the task of the caller.

    The call runs through the filters of the service, with the token the
    service requires. Arguments and results pass by reference, never
    copied or serialized, so neither side may change what the other keeps.
    A unary call may take the ``timeout`` the reference gives its method,
    else the service gives its method, else the reference, else the
    service; other calls end with ``UNIMPLEMENTED``. A generic call takes
    and returns the generic form of the arguments and the result.

    It is available while the service is served. Without one, and when
    the service stops before a call ends, the call ends with
    ``UNAVAILABLE``.

    Raises:
        ValueError: ``url`` asks for calls without a response.
    """

    def __init__(self, url: URL) -> None:
        if not url.get_parameter(RETURN_KEY, boolean, True) or not all(
            url.get_method_parameters(RETURN_KEY, boolean).values()
        ):
            raise ValueError("local calls require a response")
        self._url = url
        self._timeouts = {
            key: value for key, value in url.parameters.items() if key == TIMEOUT_KEY or key.endswith(f".{TIMEOUT_KEY}")
        }
        self._closed = False
        self._bound: _Bound | None = None
        # For the service last called generically: the format of its arguments, what makes the calls, and what
        # decodes their results.
        self._generic: tuple[LocalService, JavaSerialization, Invoke, Codec] | None = None

    @property
    def url(self) -> URL:
        return self._url

    @property
    def available(self) -> bool:
        return self._service() is not None

    async def invoke(self, invocation: Invocation) -> Result:
        service = self._service()
        if service is None:
            return Result(error=RpcError(Status.UNAVAILABLE, f"no local service {self.url.service_key}"))
        if invocation.definition.rpc_type is not RpcType.UNARY:
            return Result(error=RpcError(Status.UNIMPLEMENTED, "local calls are unary"))
        if TOKEN_KEY in invocation.attachments:
            return Result(error=RpcError(Status.INVALID_ARGUMENT, "token is reserved"))

        # 1. What depends on the service alone is derived when the service changes.
        bound = self._bound
        if bound is None or bound.service is not service:
            bound = self._bound = self._bind(service)
        attachments = MultiDict(invocation.attachments)
        if bound.token:
            attachments[TOKEN_KEY] = bound.token
        timeout = bound.timeouts.get(invocation.method)
        if timeout is None:
            timeout = method_timeout(bound.url, invocation.method)

        # 2. A generic call goes through the generic form of the service.
        invoke = service.invoker.invoke
        response = None
        if invocation.generic is not None:
            _, serialization, invoke, response = self._generic_form(service)
            attachments[GENERIC_KEY] = invocation.generic
            arguments = invoke_arguments(serialization, invocation.definition, invocation.arguments)
            invocation = attrs.evolve(invocation, arguments=arguments)

        # 3. The call runs as one the service serves, in a scope of its own that the stopping service cancels.
        with service.running() as scope, serving(attachments, peer=None):
            result = await call_within(
                timeout, invocation.method, invoke(attrs.evolve(invocation, attachments=attachments))
            )
        if scope.cancelled_caught:
            message = f"the local service {self.url.service_key} stopped before {invocation.method} completed"
            return Result(error=RpcError(Status.UNAVAILABLE, message))
        if response is not None and result.error is None:
            # A generalized value may carry Java type markers; the caller gets the plain values a remote
            # generic call returns.
            (value,) = response.decode(response.encode((result.value,)))
            return attrs.evolve(result, value=value)
        return result

    async def aclose(self) -> None:
        self._closed = True

    def _service(self) -> LocalService | None:
        return None if self._closed else _services(self._url).get(self._url.service_key)

    def _bind(self, service: LocalService) -> _Bound:
        url = service.url.update_parameters(self._timeouts)
        return _Bound(
            service=service,
            token=self._url.parameters.get(TOKEN_KEY, service.url.parameters.get(TOKEN_KEY)),
            url=url,
            timeouts={method.name: method_timeout(url, method.name) for method in service.definition.methods},
        )

    def _generic_form(self, service: LocalService) -> tuple[LocalService, JavaSerialization, Invoke, Codec]:
        """Return the format generic calls describe their arguments in, what makes them on ``service``, and what decodes their results."""
        generic = self._generic
        if generic is None or generic[0] is not service:
            serialization = get_java_serialization(
                self._url.update_parameters({SERIALIZATION_KEY: DEFAULT_JAVA_SERIALIZATION})
            )
            invoker = GenericInvoker(service.invoker.invoke, service.definition, serialization)
            generic = self._generic = (service, serialization, invoker.invoke, serialization.codec((Any,)))
        return generic
