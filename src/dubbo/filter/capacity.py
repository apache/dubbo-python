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

"""Bound the number of serving tasks and the number waiting for them."""

import logging

import anyio

from dubbo.constants import QUEUES_KEY, THREADS_KEY
from dubbo.exceptions import RpcError, Status
from dubbo.rpc.definition import RpcType
from dubbo.rpc.invocation import Invocation, Invoke, Result, method_timeout
from dubbo.url import URL

from .base import Filter

__all__ = ["CapacityFilter"]

_logger = logging.getLogger(__name__)


class CapacityFilter(Filter):
    """Share handler slots across the methods of one service.

    A queued call of a service remains in the transport's deadline and
    cancellation scope. A queued unary call of a reference has the
    ``timeout`` of its method on the reference, one second when it sets
    none, for the wait for a slot and the call together, and ends with
    ``DEADLINE_EXCEEDED`` after that. Filters rebuilt for governance changes
    retain the same active calls.

    Raises:
        ValueError: The capacity or queue length is invalid.
    """

    def __init__(self, url: URL, *, consumer: bool = False) -> None:
        threads = url.get_parameter(THREADS_KEY, int, 0)
        self._queues = url.get_parameter(QUEUES_KEY, int, 0)
        if threads <= 0 or self._queues < -1:
            raise ValueError("invalid threads or queues")
        self._consumer = consumer
        self._url = url
        key: tuple[object, ...]
        if consumer:
            key = (CapacityFilter, "consumer")
        else:
            key = (CapacityFilter, url.protocol, url.host, url.port, url.service_key)
        limiter: anyio.CapacityLimiter | None = url.scope.state.get(key)
        if limiter is None:
            limiter = url.scope.state[key] = anyio.CapacityLimiter(threads)
        self._limiter = limiter
        if self._limiter.total_tokens != threads:
            if consumer:
                raise ValueError("references sharing handler slots must agree on threads")
            self._limiter.total_tokens = threads

    async def invoke(self, call_next: Invoke, invocation: Invocation) -> Result:
        # Each call borrows its own slot, so that one made while its task holds a slot takes another.
        call = object()
        try:
            self._limiter.acquire_on_behalf_of_nowait(call)
        except anyio.WouldBlock:
            # 1. A full queue refuses the call.
            if self._queues >= 0 and self._limiter.statistics().tasks_waiting >= self._queues:
                return self._reject(invocation)

            # 2. A unary call of a reference has one timeout for its wait for a slot and its run.
            if self._consumer and invocation.definition.rpc_type is RpcType.UNARY:
                timeout = method_timeout(self._url, invocation.method)
                ran = False
                with anyio.move_on_after(timeout):
                    await self._limiter.acquire_on_behalf_of(call)
                    ran = True
                    try:
                        return await call_next(invocation)
                    finally:
                        self._limiter.release_on_behalf_of(call)
                name = f"{invocation.interface}.{invocation.method}"
                if ran:
                    message = (
                        f"{name} did not complete within {timeout:g} seconds, the wait for a consumer slot included"
                    )
                else:
                    message = f"{name} got no consumer slot within {timeout:g} seconds"
                return Result(error=RpcError(Status.DEADLINE_EXCEEDED, message))

            # 3. Any other waits within the deadline of its transport.
            await self._limiter.acquire_on_behalf_of(call)
        try:
            return await call_next(invocation)
        finally:
            self._limiter.release_on_behalf_of(call)

    def _reject(self, invocation: Invocation) -> Result:
        return Result(error=RpcError(Status.RESOURCE_EXHAUSTED, f"the queue of {invocation.interface} is full"))
