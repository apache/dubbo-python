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

"""Explicit in-process calls, visible only within a single application."""

from typing import Any

import attrs
from multidict import MultiDict

from dubbo.constants import (
    DEFAULT_JAVA_SERIALIZATION,
    DEFAULT_SHUTWAIT,
    GENERIC_KEY,
    GROUP_KEY,
    RETURN_KEY,
    SERIALIZATION_KEY,
    SHUTWAIT_KEY,
    TIMEOUT_KEY,
    TOKEN_KEY,
    VERSION_KEY,
)
from dubbo.exceptions import RpcError, Status
from dubbo.extension import Resource
from dubbo.rpc.context import serving
from dubbo.rpc.definition import RpcType, Service
from dubbo.rpc.invocation import Invocation, Invoker, Result, method_timeout
from dubbo.serialization import get_java_serialization
from dubbo.url import URL
from dubbo.utils.converters import boolean, milliseconds

from .generic import GenericInvoker, invoke_arguments
from .served import ServedService, call_within

__all__ = ["LocalExporter", "LocalInvoker"]


class LocalExporter(Resource):
    """Hold the service under its interface, group and version, without a listener or registry."""

    def __init__(self, url: URL, definition: Service, invoker: Invoker) -> None:
        self.url = url
        self.definition = definition
        self.served = ServedService(
            interface=definition.interface,
            group=url.parameters.get(GROUP_KEY, ""),
            version=url.parameters.get(VERSION_KEY, ""),
            invoker=invoker,
        )
        self._grace = url.get_parameter(SHUTWAIT_KEY, milliseconds, DEFAULT_SHUTWAIT)
        key = (LocalExporter, url.service_key)
        if key in url.scope.state:
            raise ValueError(f"duplicate local service {url.service_key!r}")
        url.scope.state[key] = self

    async def aclose(self) -> None:
        """Withdraw the service before waiting for running calls."""
        key = (LocalExporter, self.url.service_key)
        if self.url.scope.state.get(key) is self:
            del self.url.scope.state[key]
            await self.served.drain(self._grace)
            await self.served.invoker.aclose()


class LocalInvoker(Invoker):
    """Call a unary service by reference within its application."""

    def __init__(self, url: URL) -> None:
        if not url.get_parameter(RETURN_KEY, boolean, True) or not all(
            url.get_method_parameters(RETURN_KEY, boolean).values()
        ):
            raise ValueError("local calls require a response")
        self._url = url
        self._closed = False

    @property
    def url(self) -> URL:
        return self._url

    def _target(self) -> LocalExporter | None:
        if self._closed:
            return None
        return self.url.scope.state.get((LocalExporter, self.url.service_key))

    @property
    def available(self) -> bool:
        return self._target() is not None

    async def invoke(self, invocation: Invocation) -> Result:
        target = self._target()
        if target is None:
            return Result(error=RpcError(Status.UNAVAILABLE, f"no local service {self.url.service_key}"))
        if invocation.definition.rpc_type is not RpcType.UNARY:
            return Result(error=RpcError(Status.UNIMPLEMENTED, "local calls are unary"))
        if TOKEN_KEY in invocation.attachments:
            return Result(error=RpcError(Status.INVALID_ARGUMENT, "token is reserved"))
        attachments = MultiDict(invocation.attachments)
        token = self.url.parameters.get(TOKEN_KEY, target.url.parameters.get(TOKEN_KEY))
        if token:
            attachments[TOKEN_KEY] = token
        invoke = target.served.invoker.invoke
        response = None
        if invocation.generic is not None:
            serialization = get_java_serialization(
                self.url.update_parameters({SERIALIZATION_KEY: DEFAULT_JAVA_SERIALIZATION})
            )
            arguments = invoke_arguments(serialization, invocation.definition, invocation.arguments)
            attachments[GENERIC_KEY] = invocation.generic
            invocation = attrs.evolve(invocation, arguments=arguments)
            invoke = GenericInvoker(invoke, target.definition, serialization).invoke
            response = serialization.codec((Any,))
        default = method_timeout(target.url, invocation.method)
        timeout = self.url.get_parameter(TIMEOUT_KEY, milliseconds, default)
        timeout = self.url.get_parameter(f"{invocation.method}.{TIMEOUT_KEY}", milliseconds, timeout)
        with target.served.running(), serving(attachments, peer=None):
            result = await call_within(
                timeout, invocation.method, invoke(attrs.evolve(invocation, attachments=attachments))
            )
        if response is not None and result.error is None:
            # Generalization may carry Java type markers. Return the same plain
            # values as the generic consumer of a remote response.
            (value,) = response.decode(response.encode((result.value,)))
            return attrs.evolve(result, value=value)
        return result

    async def aclose(self) -> None:
        self._closed = True
